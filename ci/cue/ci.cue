package ci

import (
	"github.com/pyrlyn/ci/pipeline"
	shared "github.com/pyrlyn/ci/steps"
)

workflows: ci: {
	name: "ci"
	on: {
		push: branches: ["main"]
		pull_request:      null
		workflow_dispatch: null
	}
	concurrency: {
		group:                "${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}"
		"cancel-in-progress": true
	}
	permissions: contents: "read"
	jobs: {
		workflows: pipeline.#Generated
		python: {
			"runs-on": "${{ matrix.os }}"
			strategy: {
				"fail-fast": false
				matrix: os: ["ubuntu-latest", "macos-latest"]
			}
			steps: [{
				uses: shared.#Actions.checkout.ref
				with: "persist-credentials": false
			}, {
				uses: shared.#Actions.mise.ref
				with: version: "2026.12.10"
			}, {
				run: "mise exec -- just check"
			}]
		}
	}
}
