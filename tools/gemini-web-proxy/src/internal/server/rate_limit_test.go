package server

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"gemini-web-to-api/internal/commons/configs"

	"github.com/gofiber/fiber/v3"
	"go.uber.org/zap"
)

func TestRateLimiterExemptsAdminCookiesHealthModelsAndOptions(t *testing.T) {
	cfg := &configs.Config{
		RateLimit: configs.RateLimitConfig{
			Enabled:     true,
			WindowMs:    60000,
			MaxRequests: 2,
		},
	}
	app := NewGeminiWebToAPI(zap.NewNop(), cfg)
	app.Get("/admin/cookies", func(c fiber.Ctx) error { return c.SendStatus(fiber.StatusOK) })
	app.Post("/admin/cookies", func(c fiber.Ctx) error { return c.SendStatus(fiber.StatusOK) })
	app.Get("/openai/v1/models", func(c fiber.Ctx) error { return c.SendStatus(fiber.StatusOK) })
	app.Post("/openai/v1/chat/completions", func(c fiber.Ctx) error { return c.SendStatus(fiber.StatusOK) })

	// Repeated calls to maintenance/preflight routes must never hit 429 or eat chat quota.
	for i := 0; i < 8; i++ {
		for _, tc := range []struct {
			method string
			path   string
		}{
			{http.MethodOptions, "/admin/cookies"},
			{http.MethodGet, "/admin/cookies"},
			{http.MethodPost, "/admin/cookies"},
			{http.MethodGet, "/health"},
			{http.MethodGet, "/openai/v1/models"},
		} {
			req := httptest.NewRequest(tc.method, tc.path, nil)
			resp, err := app.Test(req)
			if err != nil {
				t.Fatalf("%s %s iter=%d: %v", tc.method, tc.path, i, err)
			}
			if resp.StatusCode == http.StatusTooManyRequests {
				t.Fatalf("%s %s iter=%d unexpectedly rate-limited with 429", tc.method, tc.path, i)
			}
		}
	}

	// Chat completions still get full quota (2 OK, then 3rd is 429).
	for i := 1; i <= 3; i++ {
		req := httptest.NewRequest(http.MethodPost, "/openai/v1/chat/completions", nil)
		resp, err := app.Test(req)
		if err != nil {
			t.Fatalf("chat iter=%d: %v", i, err)
		}
		want := http.StatusOK
		if i == 3 {
			want = http.StatusTooManyRequests
		}
		if resp.StatusCode != want {
			t.Fatalf("chat iter=%d status = %d, want %d", i, resp.StatusCode, want)
		}
	}
}
