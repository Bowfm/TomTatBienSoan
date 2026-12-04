package providers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"go.uber.org/zap"
)

// errStreamStalled reports a StreamGenerate response that stopped sending data.
// Gemini Web sometimes leaves the connection open after a failed turn (the web
// UI shows an error and offers "Redo"), so waiting for EOF would hang until the
// HTTP client timeout. The generate loop treats this error as retryable.
var errStreamStalled = errors.New("gemini stream stalled")

// IsStreamStalledError reports whether err is a stream stall timeout.
func IsStreamStalledError(err error) bool {
	return errors.Is(err, errStreamStalled)
}

// errGeminiErrorReply reports a turn whose whole answer is one of Gemini Web's
// canned failure messages, e.g. "I seem to be encountering an error. Can I try
// something else for you?". It is retryable, exactly like pressing "Redo".
var errGeminiErrorReply = errors.New("gemini replied with a canned error message")

// defaultErrorReplies are canned failure messages Gemini Web returns as an
// ordinary answer. A reply is only treated as an error when its whole text
// matches one of these, so answers that merely mention an error are kept.
var defaultErrorReplies = []string{
	"I seem to be encountering an error. Can I try something else for you?",
	"I encountered an error doing what you asked. Could you try again?",
	// Gemini also uses this wording for genuine refusals; retrying one costs up
	// to GEMINI_MAX_RETRIES extra requests and then surfaces as an error.
	"I'm having a hard time fulfilling your request. Can I help you with something else instead?",
	"Something went wrong. Please try again.",
	"Sorry, something went wrong. Please try your request again.",
	"Something went wrong.",
}

// streamSignals is what the stream reader learns from the frames seen so far.
type streamSignals struct {
	finished        bool           // the ["e", ...] end-of-response frame arrived
	sawThinking     bool           // at least one non-empty thinking label or thought text arrived
	sawAnswer       bool           // a frame carried real non-empty answer content
	bardErr         *bardError     // a BardErrorInfo frame arrived
	lastLabel       string         // latest non-empty thinking status label
	labelCount      int            // count of distinct consecutive thinking labels seen
	seenLabels      map[string]int // count of non-consecutive occurrences per thinking label
	lastThoughtText string         // latest non-empty thought text seen in candidate[37]
	thoughtUpdates  int            // count of distinct thought text updates seen
	lastAnswerText  string         // latest non-empty answer text seen
	progressed      bool           // true when the latest scan observed genuine new progress
	maxProgressGap  time.Duration  // longest observed silence gap between genuine progress events
}

// streamReadStats summarizes stream progress for slow-turn diagnostics.
type streamReadStats struct {
	LabelCount     int
	ThoughtUpdates int
	SawAnswer      bool
	Finished       bool
	MaxSilenceGap  time.Duration
}

// extractThoughtText reads Gemini Web's expandable thinking prose stored at
// payload[4][0][37] (typically `[["<markdown thought>"], [<rich-text duplicate>]]`
// or `["<thought>"]`). Preferring the primary text slice at first[37][0] avoids
// duplicating rich-text mirror blocks carried in first[37][1] on 4 Neon / 4 Carbon.
// Keeping track of it ensures both the watchdog and parseResponse recognize active
// thinking even when payload[2]["7"][5][0] status labels are absent.
func extractThoughtText(payload []interface{}) string {
	if len(payload) <= 4 {
		return ""
	}
	candidates, ok := payload[4].([]interface{})
	if !ok || len(candidates) == 0 {
		return ""
	}
	first, ok := candidates[0].([]interface{})
	if !ok || len(first) <= 37 || first[37] == nil {
		return ""
	}
	collectStrings := func(v interface{}, maxDepth int) string {
		var parts []string
		var walk func(node interface{}, depth int)
		walk = func(node interface{}, depth int) {
			if depth > maxDepth || node == nil {
				return
			}
			switch t := node.(type) {
			case string:
				if trimmed := strings.TrimSpace(t); trimmed != "" {
					parts = append(parts, trimmed)
				}
			case []interface{}:
				for _, elem := range t {
					walk(elem, depth+1)
				}
			}
		}
		walk(v, 0)
		return strings.Join(parts, "\n")
	}
	// Primary layout: first[37] is `[[primaryText...], richTextDuplicate...]`.
	// Reading element [0] when it yields text prevents duplicating the same
	// reasoning lines from rich-text nodes in element [1].
	if outer, ok := first[37].([]interface{}); ok && len(outer) > 0 {
		if primary := collectStrings(outer[0], 1); primary != "" {
			return primary
		}
	}
	return collectStrings(first[37], 2)
}

// normalizeThoughtText collapses runs of blank lines (e.g. "\n\n\n" between
// 4 Neon reasoning headings in candidates[0][37]) into single newlines so the
// exported ReasoningText matches the clean line-by-line format of status labels.
func normalizeThoughtText(text string) string {
	text = strings.ReplaceAll(text, "\r\n", "\n")
	rawLines := strings.Split(text, "\n")
	lines := make([]string, 0, len(rawLines))
	for _, line := range rawLines {
		trimmed := strings.TrimSpace(line)
		if trimmed != "" {
			lines = append(lines, trimmed)
		}
	}
	return strings.Join(lines, "\n")
}

// scanFrames inspects the complete lines of data starting at offset and returns
// the offset after the last complete line. Incomplete trailing lines are left
// for the next call.
func scanFrames(data []byte, offset int, s *streamSignals) int {
	for {
		nl := bytes.IndexByte(data[offset:], '\n')
		if nl < 0 {
			return offset
		}
		inspectFrameLine(data[offset:offset+nl], s)
		offset += nl + 1
	}
}

func inspectFrameLine(raw []byte, s *streamSignals) {
	line := strings.TrimPrefix(strings.TrimSpace(string(raw)), ")]}'")
	if !strings.HasPrefix(line, "[") {
		return
	}
	var root []interface{}
	if err := json.Unmarshal([]byte(line), &root); err != nil {
		return
	}
	for _, item := range root {
		arr, ok := item.([]interface{})
		if !ok || len(arr) == 0 {
			continue
		}
		if tag, _ := arr[0].(string); tag == "e" {
			s.finished = true
			continue
		}
		if be := extractBardErrorDetail(arr); be != nil {
			s.bardErr = be
			continue
		}
		if len(arr) < 3 {
			continue
		}
		payloadStr, ok := arr[2].(string)
		if !ok {
			continue
		}
		var payload []interface{}
		if err := json.Unmarshal([]byte(payloadStr), &payload); err != nil {
			continue
		}
		if label := extractReasoningLabel(payload); label != "" && label != s.lastLabel {
			s.sawThinking = true
			s.lastLabel = label
			s.labelCount++
			if s.seenLabels == nil {
				s.seenLabels = make(map[string]int)
			}
			s.seenLabels[label]++
			// Allow a step label to reappear legitimately once (e.g. Planning -> Searching -> Planning),
			// while stopping infinite A <-> B label oscillation without new thought prose from resetting forever.
			if s.seenLabels[label] <= 2 {
				s.progressed = true
			}
		}
		if thought := extractThoughtText(payload); thought != "" && thought != s.lastThoughtText {
			s.sawThinking = true
			s.lastThoughtText = thought
			s.thoughtUpdates++
			s.progressed = true
		}
		if len(payload) > 4 {
			if candidates, ok := payload[4].([]interface{}); ok && len(candidates) > 0 {
				if first, ok := candidates[0].([]interface{}); ok && len(first) >= 2 {
					if parts, ok := first[1].([]interface{}); ok && len(parts) > 0 {
						if reply, ok := parts[0].(string); ok && strings.TrimSpace(reply) != "" {
							s.sawAnswer = true
							if reply != s.lastAnswerText {
								s.lastAnswerText = reply
								s.progressed = true
							}
						}
					}
				}
			}
		}
		if len(payload) > 2 {
			if fields, ok := payload[2].(map[string]interface{}); ok {
				if parts, ok := fields["7"].([]interface{}); ok && len(parts) > 0 {
					if reply, ok := parts[0].(string); ok && strings.TrimSpace(reply) != "" {
						s.sawAnswer = true
						if reply != s.lastAnswerText {
							s.lastAnswerText = reply
							s.progressed = true
						}
					}
				}
			}
		}
	}
}

// readGenerateStream reads a StreamGenerate response incrementally using the
// same firstResponse window for both initial wait and thinking progress.
func readGenerateStream(ctx context.Context, body io.ReadCloser, firstResponse, idle time.Duration, onChunk func(elapsed time.Duration, chunk []byte)) ([]byte, error) {
	return readGenerateStreamWithInitial(ctx, body, 0, firstResponse, idle, onChunk)
}

// readGenerateStreamWithInitial reads a StreamGenerate response incrementally.
// When initialThink > 0, a turn that produces neither a thinking label, thought
// text, nor answer text from t=0 fails fast after initialThink — even when
// firstResponse == 0 (which disables mid-thinking cancellation once thinking
// has started). When firstResponse > 0, once thinking starts the watchdog widens
// to firstResponse and extends on new labels or thought prose until answer text
// begins (idle timeout). A zero duration disables that phase's timeout.
func readGenerateStreamWithInitial(ctx context.Context, body io.ReadCloser, initialThink, firstResponse, idle time.Duration, onChunk func(elapsed time.Duration, chunk []byte)) ([]byte, error) {
	data, _, err := readGenerateStreamDetailed(ctx, body, initialThink, firstResponse, idle, onChunk)
	return data, err
}

func readGenerateStreamDetailed(ctx context.Context, body io.ReadCloser, initialThink, firstResponse, idle time.Duration, onChunk func(elapsed time.Duration, chunk []byte)) ([]byte, streamReadStats, error) {
	type readResult struct {
		chunk []byte
		err   error
	}
	results := make(chan readResult)
	done := make(chan struct{})
	defer func() {
		close(done)
		_ = body.Close()
	}()

	go func() {
		buf := make([]byte, 32*1024)
		for {
			n, err := body.Read(buf)
			var chunk []byte
			if n > 0 {
				chunk = append([]byte(nil), buf[:n]...)
			}
			select {
			case results <- readResult{chunk: chunk, err: err}:
			case <-done:
				return
			}
			if err != nil {
				return
			}
		}
	}()

	effectiveInitial := firstResponse
	if initialThink > 0 && (firstResponse <= 0 || initialThink < firstResponse) {
		effectiveInitial = initialThink
	}

	start := time.Now()
	lastProgressAt := start
	var stallDeadline time.Time
	if effectiveInitial > 0 {
		stallDeadline = start.Add(effectiveInitial)
	}
	var data []byte
	var signals streamSignals
	offset := 0

	buildStats := func() streamReadStats {
		if gap := time.Since(lastProgressAt); gap > signals.maxProgressGap {
			signals.maxProgressGap = gap
		}
		return streamReadStats{
			LabelCount:     signals.labelCount,
			ThoughtUpdates: signals.thoughtUpdates,
			SawAnswer:      signals.sawAnswer,
			Finished:       signals.finished,
			MaxSilenceGap:  signals.maxProgressGap,
		}
	}

	formatStallErr := func(activeTimeout time.Duration) error {
		if signals.sawAnswer {
			return fmt.Errorf("%w: no new answer text for %s after the answer started (bytes=%d, labels=%d, thought_chars=%d)", errStreamStalled, activeTimeout, len(data), signals.labelCount, len(signals.lastThoughtText))
		}
		if !signals.sawThinking {
			return fmt.Errorf("%w: no initial thinking or answer for %s before the answer started (bytes=%d, labels=0)", errStreamStalled, activeTimeout, len(data))
		}
		return fmt.Errorf("%w: no new progress for %s before the answer started (bytes=%d, labels=%d, thought_chars=%d, last_label=%q)", errStreamStalled, activeTimeout, len(data), signals.labelCount, len(signals.lastThoughtText), signals.lastLabel)
	}

	for {
		var timer <-chan time.Time
		var activeTimeout time.Duration
		if signals.sawAnswer {
			activeTimeout = idle
		} else if signals.sawThinking {
			activeTimeout = firstResponse
		} else {
			activeTimeout = effectiveInitial
		}
		if activeTimeout > 0 {
			remaining := time.Until(stallDeadline)
			if remaining <= 0 {
				return data, buildStats(), formatStallErr(activeTimeout)
			}
			// Unreferenced timers are garbage collected (Go 1.23+), so no Stop.
			timer = time.NewTimer(remaining).C
		}

		select {
		case r := <-results:
			if len(r.chunk) > 0 {
				data = append(data, r.chunk...)
				if onChunk != nil {
					onChunk(time.Since(start), r.chunk)
				}
				prevSawAnswer := signals.sawAnswer
				signals.progressed = false
				offset = scanFrames(data, offset, &signals)
				if signals.progressed || (!prevSawAnswer && signals.sawAnswer) {
					now := time.Now()
					if gap := now.Sub(lastProgressAt); gap > signals.maxProgressGap {
						signals.maxProgressGap = gap
					}
					lastProgressAt = now
				}
				if signals.bardErr != nil {
					return data, buildStats(), signals.bardErr
				}
				if signals.finished {
					return data, buildStats(), nil
				}
				// Two-stage progress-aware watchdog:
				// - Before any thinking label, thought text, or answer text: fail fast at effectiveInitial (e.g. 70s).
				// - Once thinking starts: widen to firstResponse (e.g. 240s) and extend ONLY when a
				//   brand-new thinking label or updated thought prose arrives (never on 38B keepalives
				//   or identical repeated frames).
				// - Once real answer text begins: switch to idle timeout (e.g. 60s) and extend ONLY
				//   when answer text actually advances (never on 38B keepalive heartbeats).
				if signals.sawAnswer {
					if idle > 0 && (!prevSawAnswer || signals.progressed) {
						stallDeadline = time.Now().Add(idle)
					}
				} else if firstResponse > 0 && signals.progressed {
					stallDeadline = time.Now().Add(firstResponse)
				}
			}
			if r.err != nil {
				if errors.Is(r.err, io.EOF) {
					// The last frame may lack a trailing newline.
					inspectFrameLine(data[offset:], &signals)
					if signals.bardErr != nil {
						return data, buildStats(), signals.bardErr
					}
					return data, buildStats(), nil
				}
				return data, buildStats(), fmt.Errorf("failed to read generate response: %w", r.err)
			}
		case <-timer:
			return data, buildStats(), formatStallErr(activeTimeout)
		case <-ctx.Done():
			return data, buildStats(), ctx.Err()
		}
	}
}

// isErrorReply reports whether text is exactly one of the canned failure
// messages, ignoring case and surrounding whitespace.
func isErrorReply(text string, replies []string) bool {
	text = strings.TrimSpace(text)
	if text == "" {
		return false
	}
	for _, r := range replies {
		if r = strings.TrimSpace(r); r != "" && strings.EqualFold(text, r) {
			return true
		}
	}
	return false
}

// streamDebugLogger logs every received chunk when GEMINI_DEBUG_STREAM=1, which
// helps capture new Gemini Web failure shapes.
func (c *Client) streamDebugLogger() func(time.Duration, []byte) {
	if os.Getenv("GEMINI_DEBUG_STREAM") != "1" {
		return nil
	}
	return func(elapsed time.Duration, chunk []byte) {
		s := string(chunk)
		if len(s) > 600 {
			s = s[:300] + " ... " + s[len(s)-300:]
		}
		c.log.Info("Gemini stream chunk",
			zap.Int64("ms", elapsed.Milliseconds()),
			zap.Int("bytes", len(chunk)),
			zap.String("data", s),
		)
	}
}
