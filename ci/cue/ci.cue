package ci

import (
	"github.com/pyrlyn/ci/pipeline"
	shared "github.com/pyrlyn/ci/steps"
)

// The type check and the tests (`just check`), on Linux first and then on macOS. A failed job stops
// the rest. A pull request starts CI once, when it is opened or marked ready for review; drafts and
// later pushes start nothing. Comment `/ci` or `run ci` on the pull request to run it for the last
// commit (ci-command.yml). GitHub does not count such a run on the pull request, so `manual-result`
// copies its result to the commit.
workflows: ci: {
	name: "ci"
	on: {
		push: branches:      ["main"]
		pull_request: types: pipeline.#PullRequestTypes
		workflow_dispatch: null
	}
	concurrency: pipeline.#Concurrency
	permissions: contents: "read"
	jobs: {
		workflows: pipeline.#Generated
		linux: _check & {
			name:      "python (ubuntu-latest)"
			needs:     ["workflows"]
			"runs-on": "ubuntu-latest"
		}
		macos: _check & {
			name:      "python (macos-latest)"
			needs:     ["linux"]
			"runs-on": "macos-latest"
		}
		"manual-result": pipeline.#ManualResult & {needs: ["workflows", "linux", "macos"]}
	}
}

_check: {
	name:      string
	needs:     [...string]
	"runs-on": string
	steps: [{
		uses: shared.#Actions.checkout.ref
		with: "persist-credentials": false
	}, {
		uses: shared.#Actions.mise.ref
		with: version: "2026.12.15"
	}, {
		run: "mise exec -- just check"
	}]
}
