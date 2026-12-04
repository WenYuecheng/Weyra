// Added to the pinned skill-up checkout through a Go build overlay.
package judge

import (
	"path/filepath"
	"testing"

	"github.com/alibaba/skill-up/internal/config"
)

func TestWeyraCodeStatsSmoke(t *testing.T) {
	root, err := filepath.Abs(filepath.Join("..", "..", "examples", "code-stats", "evals"))
	if err != nil {
		t.Fatal(err)
	}
	fixture, err := config.NewLoader(filepath.Join(root, "eval.yaml")).LoadCaseConfig(
		filepath.Join("evals", "cases", "exclude-dependencies.yaml"),
	)
	if err != nil {
		t.Fatal(err)
	}
	grader := NewRuleBasedJudge(fixture.Judge)
	for _, tc := range []struct {
		name, output string
		want         Status
	}{
		{"counts_dependencies", "- Total Files: 4\n| .go | 2 | 100 |\n| .md | 1 | 10 |\n| .js | 1 | 50 |", StatusFail},
		{"wrong_format", "Total Files: 3\n.go: 2\n.md: 1\n", StatusFail},
		{"excludes_dependencies", "- Total Files: 3\n| .go | 2 | 100 |\n| .md | 1 | 10 |", StatusPass},
	} {
		t.Run(tc.name, func(t *testing.T) {
			result, err := grader.Evaluate(t.Context(), Input{FinalMessage: tc.output})
			if err != nil {
				t.Fatal(err)
			}
			if result.Status != tc.want {
				t.Fatalf("status %s; expected %s", result.Status, tc.want)
			}
		})
	}
}
