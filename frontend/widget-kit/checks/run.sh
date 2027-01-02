#!/bin/sh
# Runs a browser check in Playwright's container: frontend/widget-kit/checks/run.sh leaks.mjs
# Needs Docker, and `npm ci && npm run build:kit` in frontend/ before.
set -e
cd "$(dirname "$0")/../.."
node widget-kit/checks/walls.mjs
version=$(node -p "require('playwright-core/package.json').version")
# Not `--network none`: WebKit looks nothing up without a network, and its silence would prove nothing.
exec docker run --rm --init --ipc=host --memory=4g --cpus="${CPUS:-4}" -v "$PWD:/frontend:ro" -w /frontend \
	"mcr.microsoft.com/playwright:v$version-noble" timeout 170 node "widget-kit/checks/$1"
