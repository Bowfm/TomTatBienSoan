package providers

import (
	"context"
	"errors"
	"io"
	"strings"
	"testing"
	"time"
)

const (
	frameStart  = `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"18\":\"r_1\",\"44\":true}]"]]`
	frameAnswer = `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],null,null,[[\"rc_1\",[\"OK\"]]]]"]]`
	frameEnd    = `[["e",10,null,null,123]]`
	frameBard   = `[["wrb.fr",null,null,null,null,[13,null,[["type.googleapis.com/assistant.boq.bard.application.BardErrorInfo",[1100]]]]]]`
)

// pipeBody returns a body whose writes the test controls.
func pipeBody() (*io.PipeReader, *io.PipeWriter) { return io.Pipe() }

func writeLines(w *io.PipeWriter, lines ...string) {
	for _, l := range lines {
		_, _ = w.Write([]byte(l + "\n"))
	}
}

func TestReadGenerateStreamReturnsOnEndFrameWithoutEOF(t *testing.T) {
	r, w := pipeBody()
	go writeLines(w, ")]}'", "", "10", frameStart, "20", frameAnswer, "5", frameEnd)
	// w is never closed: the reader must not wait for EOF.

	start := time.Now()
	data, err := readGenerateStream(context.Background(), r, 2*time.Second, 2*time.Second, nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if time.Since(start) > time.Second {
		t.Fatalf("reader waited for EOF instead of stopping at the end frame")
	}
	resp, err := (&Client{}).parseResponse(string(data))
	if err != nil || resp.Text != "OK" {
		t.Fatalf("parse = %v, %v; want text OK", resp, err)
	}
}

func TestReadGenerateStreamStallsBeforeAnswer(t *testing.T) {
	r, w := pipeBody()
	go writeLines(w, ")]}'", "10", frameStart)
	defer w.Close()

	_, err := readGenerateStream(context.Background(), r, 150*time.Millisecond, time.Second, nil)
	if !errors.Is(err, errStreamStalled) {
		t.Fatalf("err = %v, want errStreamStalled", err)
	}
	if !strings.Contains(err.Error(), "before the answer started") {
		t.Fatalf("err = %v, want phase 'before the answer started'", err)
	}
}

func TestReadGenerateStreamStallsWhenThinkingLabelRepeatsWithoutProgress(t *testing.T) {
	r, w := pipeBody()
	frameThinking := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"7\":[null,null,null,null,null,[\"Still thinking...\"]],\"44\":true}]"]]`
	go func() {
		writeLines(w, ")]}'", "10", frameStart)
		ticker := time.NewTicker(45 * time.Millisecond)
		defer ticker.Stop()
		for i := 0; i < 10; i++ {
			<-ticker.C
			if _, err := w.Write([]byte("20\n" + frameThinking + "\n")); err != nil {
				return
			}
		}
	}()
	defer w.Close()

	start := time.Now()
	_, err := readGenerateStream(context.Background(), r, 160*time.Millisecond, 5*time.Second, nil)
	elapsed := time.Since(start)
	if !errors.Is(err, errStreamStalled) {
		t.Fatalf("err = %v, want errStreamStalled", err)
	}
	if !strings.Contains(err.Error(), "before the answer started") {
		t.Fatalf("err = %v, want phase 'before the answer started'", err)
	}
	if elapsed > 450*time.Millisecond {
		t.Fatalf("repeated identical thinking frames reset deadline: elapsed=%v", elapsed)
	}
}

func TestReadGenerateStreamExtendsDeadlineWhenNewThinkingLabelsArrive(t *testing.T) {
	r, w := pipeBody()
	labels := []string{"Step 1", "Step 2", "Step 3", "Step 4"}
	go func() {
		writeLines(w, ")]}'", "10", frameStart)
		for _, lbl := range labels {
			time.Sleep(55 * time.Millisecond)
			frame := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"7\":[null,null,null,null,null,[\"` + lbl + `\"]],\"44\":true}]"]]`
			if _, err := w.Write([]byte("20\n" + frame + "\n")); err != nil {
				return
			}
		}
		time.Sleep(55 * time.Millisecond)
		writeLines(w, "20", frameAnswer, "5", frameEnd)
	}()
	defer w.Close()

	// Total thinking takes ~275ms > firstResponse (130ms), yet every new label extends the watchdog.
	data, err := readGenerateStream(context.Background(), r, 130*time.Millisecond, 130*time.Millisecond, nil)
	if err != nil {
		t.Fatalf("active thinking stream should not be aborted: %v", err)
	}
	resp, err := (&Client{}).parseResponse(string(data))
	if err != nil || resp.Text != "OK" {
		t.Fatalf("parse = %v, %v; want text OK", resp, err)
	}
	if !strings.Contains(resp.ReasoningText, "Step 4") {
		t.Fatalf("expected collected reasoning labels, got %q", resp.ReasoningText)
	}
}

func TestReadGenerateStreamIgnoresEmptyCandidateFrameBeforeAnswer(t *testing.T) {
	r, w := pipeBody()
	emptyCandidate := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],null,null,[[\"rc_1\",[\"\"]]]]"]]`
	go func() {
		writeLines(w, ")]}'", "10", frameStart, "20", emptyCandidate)
		time.Sleep(130 * time.Millisecond) // longer than idle=70ms, shorter than firstResponse=300ms
		writeLines(w, "20", frameAnswer, "5", frameEnd)
	}()
	defer w.Close()

	data, err := readGenerateStream(context.Background(), r, 300*time.Millisecond, 70*time.Millisecond, nil)
	if err != nil {
		t.Fatalf("empty candidate frame wrongly triggered idle timeout: %v", err)
	}
	resp, err := (&Client{}).parseResponse(string(data))
	if err != nil || resp.Text != "OK" {
		t.Fatalf("parse = %v, %v; want text OK", resp, err)
	}
}

func TestReadGenerateStreamTwoStageInitialVsActiveThinkingTimeout(t *testing.T) {
	// Case 1: silent from t=0 -> fails fast at initialThink (100ms), well before firstResponse (400ms).
	r1, w1 := pipeBody()
	go writeLines(w1, ")]}'", "10", frameStart)
	defer w1.Close()

	start1 := time.Now()
	_, err1 := readGenerateStreamWithInitial(context.Background(), r1, 100*time.Millisecond, 400*time.Millisecond, 400*time.Millisecond, nil)
	elapsed1 := time.Since(start1)
	if !errors.Is(err1, errStreamStalled) || !strings.Contains(err1.Error(), "no initial thinking or answer") {
		t.Fatalf("case1 err = %v, want initial thinking stall", err1)
	}
	if elapsed1 > 280*time.Millisecond {
		t.Fatalf("case1 did not fail fast at initialThink: elapsed=%v", elapsed1)
	}

	// Case 2: first thinking label arrives within initialThink (40ms < 100ms) -> widens to firstResponse (260ms),
	// so a 170ms thinking pause (> initialThink, < firstResponse) succeeds without premature abort.
	r2, w2 := pipeBody()
	frameLabel1 := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"7\":[null,null,null,null,null,[\"Step 1\"]],\"44\":true}]"]]`
	go func() {
		writeLines(w2, ")]}'", "10", frameStart)
		time.Sleep(40 * time.Millisecond)
		writeLines(w2, "20", frameLabel1)
		time.Sleep(170 * time.Millisecond)
		writeLines(w2, "20", frameAnswer, "5", frameEnd)
	}()
	defer w2.Close()

	data2, err2 := readGenerateStreamWithInitial(context.Background(), r2, 100*time.Millisecond, 260*time.Millisecond, 260*time.Millisecond, nil)
	if err2 != nil {
		t.Fatalf("case2 should widen to firstResponse after first thinking label, got %v", err2)
	}
	resp2, err := (&Client{}).parseResponse(string(data2))
	if err != nil || resp2.Text != "OK" {
		t.Fatalf("case2 parse = %v, %v; want OK", resp2, err)
	}
}

func TestReadGenerateStreamStallsAfterAnswerUsesIdleTimeout(t *testing.T) {
	r, w := pipeBody()
	go writeLines(w, ")]}'", "20", frameAnswer)
	defer w.Close()

	start := time.Now()
	_, err := readGenerateStream(context.Background(), r, 5*time.Second, 150*time.Millisecond, nil)
	if !errors.Is(err, errStreamStalled) {
		t.Fatalf("err = %v, want errStreamStalled", err)
	}
	if time.Since(start) > 2*time.Second {
		t.Fatalf("idle timeout not applied after the answer started")
	}
}

func TestReadGenerateStreamFailsFastOnBardError(t *testing.T) {
	r, w := pipeBody()
	go writeLines(w, ")]}'", "30", frameBard)
	defer w.Close()

	_, err := readGenerateStream(context.Background(), r, 5*time.Second, 5*time.Second, nil)
	var be *bardError
	if !errors.As(err, &be) {
		t.Fatalf("err = %v, want *bardError", err)
	}
}

func TestReadGenerateStreamEOFWithoutTrailingNewline(t *testing.T) {
	body := io.NopCloser(strings.NewReader(")]}'\n\n20\n" + frameAnswer + "\n5\n" + frameEnd))
	data, err := readGenerateStream(context.Background(), body, time.Second, time.Second, nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(string(data), frameEnd) {
		t.Fatalf("data truncated: %q", data)
	}
}

func TestReadGenerateStreamDisabledTimeoutsWaitForEOF(t *testing.T) {
	r, w := pipeBody()
	go func() {
		writeLines(w, ")]}'", "10", frameStart)
		time.Sleep(200 * time.Millisecond)
		writeLines(w, "20", frameAnswer)
		_ = w.Close()
	}()
	data, err := readGenerateStream(context.Background(), r, 0, 0, nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(string(data), "rc_1") {
		t.Fatalf("answer frame missing: %q", data)
	}
}

func TestReadGenerateStreamHonoursContext(t *testing.T) {
	r, w := pipeBody()
	defer w.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	_, err := readGenerateStream(ctx, r, 0, 0, nil)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("err = %v, want context.DeadlineExceeded", err)
	}
}

func TestIsErrorReply(t *testing.T) {
	cases := []struct {
		text string
		want bool
	}{
		{"I seem to be encountering an error. Can I try something else for you?", true},
		{"I encountered an error doing what you asked. Could you try again?", true},
		{"I'm having a hard time fulfilling your request. Can I help you with something else instead?", true},
		{"  i seem to be encountering an error. can i try something else for you?\n", true},
		{"OK", false},
		{"", false},
		{"Here is why I seem to be encountering an error. Can I try something else for you? in your code", false},
	}
	for _, c := range cases {
		if got := isErrorReply(c.text, defaultErrorReplies); got != c.want {
			t.Errorf("isErrorReply(%q) = %v, want %v", c.text, got, c.want)
		}
	}
	if isErrorReply("OK", nil) {
		t.Error("empty pattern list must never match")
	}
}

func TestReadGenerateStreamRateLimit1155PreservesMessageAndFlag(t *testing.T) {
	frame1155 := `[["wrb.fr",null,null,null,null,[13,null,[["type.googleapis.com/assistant.boq.bard.application.BardErrorInfo",[1155,null,"Too many requests. Try again later. (1155)"]]]]]]`
	r, w := pipeBody()
	go func() {
		writeLines(w, ")]}'", "10", frameStart, "172", frame1155)
		_ = w.Close()
	}()

	_, err := readGenerateStream(context.Background(), r, 5*time.Second, 5*time.Second, nil)
	if !IsRateLimitError(err) {
		t.Fatalf("expected IsRateLimitError(err) == true, got err=%v", err)
	}
	if !strings.Contains(err.Error(), "Too many requests. Try again later. (1155)") {
		t.Fatalf("expected Google server message in error, got %q", err.Error())
	}
}

func TestReadGenerateStreamIgnoresKeepaliveHeartbeatsAfterAnswerStarted(t *testing.T) {
	r, w := pipeBody()
	keepalive := `[["wrb.fr",null,"[{\"37\":[0]}]"]]`
	go func() {
		writeLines(w, ")]}'", "20", frameAnswer)
		ticker := time.NewTicker(40 * time.Millisecond)
		defer ticker.Stop()
		for i := 0; i < 12; i++ {
			<-ticker.C
			if _, err := w.Write([]byte("36\n" + keepalive + "\n")); err != nil {
				return
			}
		}
	}()
	defer w.Close()

	start := time.Now()
	_, err := readGenerateStream(context.Background(), r, 5*time.Second, 130*time.Millisecond, nil)
	elapsed := time.Since(start)
	if !errors.Is(err, errStreamStalled) {
		t.Fatalf("err = %v, want errStreamStalled", err)
	}
	if !strings.Contains(err.Error(), "after the answer started") {
		t.Fatalf("err = %v, want phase 'after the answer started'", err)
	}
	if elapsed > 400*time.Millisecond {
		t.Fatalf("38-byte keepalive heartbeats extended answer idle deadline: elapsed=%v", elapsed)
	}
}

func TestReadGenerateStreamExtendsDeadlineOnCandidate37ThoughtGrowthUnderSameLabel(t *testing.T) {
	r, w := pipeBody()
	// Build a candidate[0] frame with empty reply text [""] and growing thought text at index 37.
	buildThoughtFrame := func(thought string) string {
		cand := make([]interface{}, 38)
		cand[0] = "rc_1"
		cand[1] = []interface{}{""}
		cand[37] = []interface{}{[]interface{}{thought}}
		payload := []interface{}{nil, []interface{}{"c_1", "r_1"}, nil, nil, []interface{}{cand}}
		return buildWireLine(t, payload)
	}
	labelFrame := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"7\":[null,null,null,null,null,[\"Trimming Vietnamese text\"]],\"44\":true}]"]]`

	go func() {
		writeLines(w, ")]}'", "10", frameStart, "20", labelFrame)
		thoughts := []string{
			"Drafting paragraph 1...",
			"Drafting paragraph 1... Counting 42 words.",
			"Drafting paragraph 1... Counting 42 words. Trimming paragraph 2 to 38 words.",
			"Drafting paragraph 1... Counting 42 words. Trimming paragraph 2 to 38 words. Final check: 80 words OK.",
		}
		for _, th := range thoughts {
			time.Sleep(55 * time.Millisecond)
			if _, err := w.Write([]byte("100\n" + buildThoughtFrame(th) + "\n")); err != nil {
				return
			}
		}
		time.Sleep(55 * time.Millisecond)
		writeLines(w, "20", frameAnswer, "5", frameEnd)
	}()
	defer w.Close()

	// Total thinking takes ~275ms > firstResponse (130ms) under a single label,
	// yet growing candidate[37] thought prose must extend the watchdog cleanly.
	data, err := readGenerateStreamWithInitial(context.Background(), r, 100*time.Millisecond, 130*time.Millisecond, 130*time.Millisecond, nil)
	if err != nil {
		t.Fatalf("active candidate[37] thought stream should not be aborted: %v", err)
	}
	resp, err := (&Client{}).parseResponse(string(data))
	if err != nil || resp.Text != "OK" {
		t.Fatalf("parse = %v, %v; want text OK", resp, err)
	}
}

func TestReadGenerateStreamStopsInfiniteAlternatingLabelOscillationWithoutNewThought(t *testing.T) {
	r, w := pipeBody()
	frameA := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"7\":[null,null,null,null,null,[\"Label A\"]],\"44\":true}]"]]`
	frameB := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"7\":[null,null,null,null,null,[\"Label B\"]],\"44\":true}]"]]`
	go func() {
		writeLines(w, ")]}'", "10", frameStart)
		ticker := time.NewTicker(40 * time.Millisecond)
		defer ticker.Stop()
		for i := 0; i < 20; i++ {
			<-ticker.C
			f := frameA
			if i%2 == 1 {
				f = frameB
			}
			if _, err := w.Write([]byte("20\n" + f + "\n")); err != nil {
				return
			}
		}
	}()
	defer w.Close()

	start := time.Now()
	_, err := readGenerateStream(context.Background(), r, 130*time.Millisecond, 5*time.Second, nil)
	elapsed := time.Since(start)
	if !errors.Is(err, errStreamStalled) {
		t.Fatalf("err = %v, want errStreamStalled", err)
	}
	if elapsed > 600*time.Millisecond {
		t.Fatalf("alternating labels A <-> B extended deadline indefinitely: elapsed=%v", elapsed)
	}
}

func TestReadGenerateStreamInitialTimeoutWorksWhenPostThinkingDisabled(t *testing.T) {
	// Case 1: firstResponse=0, idle=0, initialThink=100ms, 0 labels -> MUST still fail fast at ~100ms.
	r1, w1 := pipeBody()
	go writeLines(w1, ")]}'", "10", frameStart)
	defer w1.Close()

	start1 := time.Now()
	_, err1 := readGenerateStreamWithInitial(context.Background(), r1, 100*time.Millisecond, 0, 0, nil)
	elapsed1 := time.Since(start1)
	if !errors.Is(err1, errStreamStalled) || !strings.Contains(err1.Error(), "no initial thinking or answer") {
		t.Fatalf("case1 err = %v, want initial thinking stall", err1)
	}
	if elapsed1 > 300*time.Millisecond {
		t.Fatalf("case1 did not fail fast at initialThink when firstResponse=0: elapsed=%v", elapsed1)
	}

	// Case 2: firstResponse=0, idle=0, initialThink=100ms, >=1 label arrives at 30ms,
	// then Google goes completely silent for 260ms (> 2.5x initialThink) -> MUST NOT cancel, must finish!
	r2, w2 := pipeBody()
	frameLabel1 := `[["wrb.fr",null,"[null,[\"c_1\",\"r_1\"],{\"7\":[null,null,null,null,null,[\"Step 1\"]],\"44\":true}]"]]`
	go func() {
		writeLines(w2, ")]}'", "10", frameStart)
		time.Sleep(30 * time.Millisecond)
		writeLines(w2, "20", frameLabel1)
		time.Sleep(260 * time.Millisecond)
		writeLines(w2, "20", frameAnswer, "5", frameEnd)
	}()
	defer w2.Close()

	data2, err2 := readGenerateStreamWithInitial(context.Background(), r2, 100*time.Millisecond, 0, 0, nil)
	if err2 != nil {
		t.Fatalf("case2 must never cancel once a label arrived (firstResponse=0), got %v", err2)
	}
	resp2, err := (&Client{}).parseResponse(string(data2))
	if err != nil || resp2.Text != "OK" {
		t.Fatalf("case2 parse = %v, %v; want OK", resp2, err)
	}
}
