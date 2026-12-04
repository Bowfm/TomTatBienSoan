package providers

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"sync"
	"testing"
	"time"

	"go.uber.org/zap"
)

func TestGenerateContentRejectsSilentLoggedOutFallbackOnMissingReasoning(t *testing.T) {
	model := generationTestModels()[0]
	checks := 0
	client := &Client{
		at:           "test-token",
		cookieHeader: "__Secure-1PSID=abc; __Secure-1PSIDTS=def",
		cookies:      &CookieStore{Secure1PSID: "abc", Secure1PSIDTS: "def"},
		cachedModels: []geminiModel{model},
		healthy:      true,
		log:          zap.NewNop(),
		sessionCheckFn: func(ctx context.Context) error {
			checks++
			return errors.New("authentication failed: GEMINI_COOKIES is invalid or expired; copy the complete Cookie header from Gemini Web")
		},
	}
	stubGenerationTransport(t, func(r *http.Request, inner []interface{}) {})

	_, err := client.GenerateContent(context.Background(), "Hello", WithModel(model.ID), WithThinkingLevel("high"))
	if err == nil {
		t.Fatal("expected SessionExpiredError when session is signed out and thinking is empty")
	}
	if !IsSessionExpiredError(err) {
		t.Fatalf("expected IsSessionExpiredError(err)=true, got: %v", err)
	}
	if checks != 1 {
		t.Fatalf("expected 1 session check, got %d", checks)
	}
	if client.IsHealthy() {
		t.Fatal("expected client to be marked unhealthy after session expiration")
	}
	if got := client.ListModels(); len(got) != 0 {
		t.Fatalf("expected cachedModels to be cleared after session expiration, got %d models", len(got))
	}
}

func TestGenerateContentAllowsZeroReasoningWhenSessionStillValidOrTransientCheckError(t *testing.T) {
	for _, tc := range []struct {
		name     string
		checkErr error
	}{
		{"valid_session", nil},
		{"transient_network_error", errors.New("failed to reach gemini app: i/o timeout")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			model := generationTestModels()[0]
			checks := 0
			client := &Client{
				at:           "test-token",
				cookieHeader: "__Secure-1PSID=abc; __Secure-1PSIDTS=def",
				cookies:      &CookieStore{Secure1PSID: "abc", Secure1PSIDTS: "def"},
				cachedModels: []geminiModel{model},
				healthy:      true,
				log:          zap.NewNop(),
				sessionCheckFn: func(ctx context.Context) error {
					checks++
					return tc.checkErr
				},
			}
			stubGenerationTransport(t, func(r *http.Request, inner []interface{}) {})

			resp, err := client.GenerateContent(context.Background(), "Hello", WithModel(model.ID), WithThinkingLevel("medium"))
			if err != nil {
				t.Fatalf("unexpected error for %s: %v", tc.name, err)
			}
			if resp == nil || resp.Text != "ok" {
				t.Fatalf("unexpected response: %+v", resp)
			}
			if checks != 1 {
				t.Fatalf("expected 1 session check, got %d", checks)
			}
			if !client.IsHealthy() {
				t.Fatalf("client should stay healthy for %s", tc.name)
			}
		})
	}
}

func TestGenerateContentSkipsSessionCheckForLowThinkingLevel(t *testing.T) {
	model := generationTestModels()[0]
	checks := 0
	client := &Client{
		at:           "test-token",
		cookieHeader: "__Secure-1PSID=abc; __Secure-1PSIDTS=def",
		cookies:      &CookieStore{Secure1PSID: "abc", Secure1PSIDTS: "def"},
		cachedModels: []geminiModel{model},
		healthy:      true,
		log:          zap.NewNop(),
		sessionCheckFn: func(ctx context.Context) error {
			checks++
			return errors.New("authentication failed: SNlM0e not found")
		},
	}
	stubGenerationTransport(t, func(r *http.Request, inner []interface{}) {})

	resp, err := client.GenerateContent(context.Background(), "Hello", WithModel(model.ID), WithThinkingLevel("low"))
	if err != nil || resp == nil || resp.Text != "ok" {
		t.Fatalf("expected low-thinking request to succeed without session probe, resp=%+v err=%v", resp, err)
	}
	if checks != 0 {
		t.Fatalf("expected 0 session checks for low thinking level, got %d", checks)
	}
}

func TestVerifySessionAfterMissingReasoningAndUpdateCookiesNoDeadlock(t *testing.T) {
	t.Chdir(t.TempDir())
	model := generationTestModels()[0]
	var client *Client
	client = &Client{
		at:           "test-token",
		cookieHeader: "__Secure-1PSID=abc; __Secure-1PSIDTS=ts0",
		cookies:      &CookieStore{Secure1PSID: "abc", Secure1PSIDTS: "ts0"},
		cachedModels: []geminiModel{model},
		healthy:      true,
		log:          zap.NewNop(),
		sessionValidator: func(ctx context.Context, cookieHeader string) error {
			time.Sleep(1 * time.Millisecond)
			return nil
		},
		sessionCheckFn: func(ctx context.Context) error {
			// Simulate the production path that acquires sessionMu while checking the session.
			client.sessionMu.Lock()
			time.Sleep(1 * time.Millisecond)
			client.sessionMu.Unlock()
			return nil
		},
	}

	done := make(chan struct{})
	go func() {
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			for i := 0; i < 40; i++ {
				_ = client.verifySessionAfterMissingReasoning(context.Background())
			}
		}()
		go func() {
			defer wg.Done()
			for i := 1; i <= 40; i++ {
				hdr := fmt.Sprintf("__Secure-1PSID=abc; __Secure-1PSIDTS=ts%d", i)
				_, _ = client.UpdateCookies(context.Background(), hdr)
			}
		}()
		wg.Wait()
		close(done)
	}()

	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("deadlock detected between verifySessionAfterMissingReasoning and UpdateCookies")
	}
}
