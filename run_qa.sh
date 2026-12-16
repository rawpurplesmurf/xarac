#!/usr/bin/env bash
set -eo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${BLUE}================================================================${NC}"
echo -e "${BLUE}            XarAC — Unified QA & E2E Verification Suite         ${NC}"
echo -e "${BLUE}================================================================${NC}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${REPO_ROOT}"

RUN_SELENIUM="${RUN_SELENIUM:-false}"
RUN_CYPRESS="${RUN_CYPRESS:-false}"
for arg in "$@"; do
    case "${arg}" in
        --selenium) RUN_SELENIUM="true" ;;
        --cypress) RUN_CYPRESS="true" ;;
        --all) RUN_SELENIUM="true"; RUN_CYPRESS="true" ;;
    esac
done

# Activate compatible virtualenv if available
if [ -d ".venv" ] && [ -f ".venv/bin/activate" ] && .venv/bin/python -c "import pytest" 2>/dev/null; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
elif [ -d "venv" ] && [ -f "venv/bin/activate" ] && venv/bin/python -c "import pytest" 2>/dev/null; then
    # shellcheck disable=SC1091
    source venv/bin/activate
fi

FAILED_STEPS=()

# 1. Ruff Linting
echo -e "\n${YELLOW}[1/5] Running Ruff syntax & style lint checks...${NC}"
if ruff check src/ tests/ e2e/seed_demo_server.py; then
    echo -e "${GREEN}✓ Ruff linting passed.${NC}"
else
    echo -e "${RED}✗ Ruff linting failed.${NC}"
    FAILED_STEPS+=("Ruff Linting")
fi

# 2. Bandit Static Security Analysis
echo -e "\n${YELLOW}[2/5] Running Bandit SAST scan on src/...${NC}"
if command -v bandit >/dev/null 2>&1; then
    if bandit -r src/ -q; then
        echo -e "${GREEN}✓ Bandit security scan passed.${NC}"
    else
        echo -e "${RED}✗ Bandit detected issues.${NC}"
        FAILED_STEPS+=("Bandit SAST")
    fi
else
    echo -e "${YELLOW}ℹ Bandit not installed in active environment; skipping local SAST.${NC}"
fi

# 3. Pytest Offline Unit Suite & Coverage (>= 80%)
echo -e "\n${YELLOW}[3/5] Running Pytest offline unit test suite & coverage (>= 80%)...${NC}"
if PYTHONPATH=src pytest -v; then
    echo -e "${GREEN}✓ Pytest offline unit suite & coverage passed.${NC}"
else
    echo -e "${RED}✗ Pytest offline unit suite failed.${NC}"
    FAILED_STEPS+=("Pytest Unit & Coverage")
fi

# 4. Headless Chrome Selenium E2E Suite
if [ "${RUN_SELENIUM}" = "true" ]; then
    echo -e "\n${YELLOW}[4/5] Running Headless Chrome Selenium E2E browser suite...${NC}"
    if PYTHONPATH=src pytest -v -o addopts="" -m selenium tests/test_ui_selenium.py; then
        echo -e "${GREEN}✓ Selenium E2E browser suite passed.${NC}"
    else
        echo -e "${RED}✗ Selenium E2E browser suite failed.${NC}"
        FAILED_STEPS+=("Selenium E2E")
    fi
else
    echo -e "\n${BLUE}[4/5] Skipping Selenium E2E (pass --selenium or --all to run).${NC}"
fi

# 5. Cypress E2E Suite with MP4 Video Recordings
if [ "${RUN_CYPRESS}" = "true" ]; then
    echo -e "\n${YELLOW}[5/5] Running Cypress E2E suite & capturing MP4 recordings...${NC}"
    if "${REPO_ROOT}/e2e/run_cypress.sh"; then
        echo -e "${GREEN}✓ Cypress E2E suite & MP4 recordings passed.${NC}"
    else
        echo -e "${RED}✗ Cypress E2E suite failed.${NC}"
        FAILED_STEPS+=("Cypress E2E")
    fi
else
    echo -e "\n${BLUE}[5/5] Skipping Cypress E2E recordings (pass --cypress or --all to run).${NC}"
fi

echo -e "\n${BLUE}================================================================${NC}"
if [ ${#FAILED_STEPS[@]} -eq 0 ]; then
    echo -e "${GREEN}  ✓ ALL QA VERIFICATION CHECKS PASSED!${NC}"
    echo -e "${BLUE}================================================================${NC}"
    exit 0
else
    echo -e "${RED}  ✗ QA VERIFICATION FAILED:${NC}"
    for step in "${FAILED_STEPS[@]}"; do
        echo -e "${RED}    - ${step}${NC}"
    done
    echo -e "${BLUE}================================================================${NC}"
    exit 1
fi
