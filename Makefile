.DEFAULT_GOAL := help

define PRINT_HELP_PYSCRIPT
import re, sys

for line in sys.stdin:
    match = re.match(r'^([a-zA-Z_-]+):.*?## (.*)$$', line)
    if match:
        target, help = match.groups()
        print("%-40s %s" % (target, help))
endef
export PRINT_HELP_PYSCRIPT

TEST_REGION="us-west-2"
TEST_ROLE="arn:aws:iam::303467602807:role/actions-runner-tester"
TEST_SELECTOR="token-noble-aws-6"
# The secret with the private key of infrahouse-actions-runner-test, the tests' own GitHub App, by name, and its
# region. Only the test role can read it. The kms case of test_module imports it into a new KMS key on every run
# (SEC-46).
GITHUB_APP_PEM_SECRET="infrahouse-actions-runner-test-app-key"
GITHUB_APP_PEM_SECRET_REGION="us-west-1"

help: install-hooks
	@python -c "$$PRINT_HELP_PYSCRIPT" < Makefile

.PHONY: install-hooks
install-hooks:  ## Install repo hooks
	@echo "Checking and installing hooks"
	@test -d .git/hooks || (echo "Looks like you are not in a Git repo" ; exit 1)
	@test -L .git/hooks/pre-commit || ln -fs ../../hooks/pre-commit .git/hooks/pre-commit
	@chmod +x .git/hooks/pre-commit
	@test -L .git/hooks/commit-msg || ln -fs ../../hooks/commit-msg .git/hooks/commit-msg
	@chmod +x .git/hooks/commit-msg


# CI runs this. Two live tests of the pools with runnerd mode off are left to runs by hand, for their two and a half
# hours:
# - test_upgrade_from_7_0_1_with_mode_off, that such a pool doesn't change: never here. The offline tests of its rule,
#   in the same file, do run here. By hand: make test-clean TEST_SELECTOR=test_upgrade_from_7_0_1
# - test_module, such a pool at work: a real runner registers, comes back from the warm pool, and leaves GitHub. That is
#   the work of the Lambdas in modules/, so it runs here when modules/ differs from main, or when main can't be read.
#   By hand: make test-clean TEST_SELECTOR=noble-aws-6
.PHONY: test
test:  ## Run CI's tests, test_module among them only when modules/ differs from main
	@leave_out=; \
	if git fetch --quiet origin main && git diff --quiet FETCH_HEAD -- modules; then \
		echo "modules/ is as on main: test_module is left out"; \
		leave_out="--deselect=tests/test_module.py::test_module["; \
	fi; \
	pytest -xvvs $${leave_out:+"$$leave_out"} \
		--deselect=tests/test_upgrade_mode_off.py::test_upgrade_from_7_0_1_with_mode_off \
		--test-role-arn=${TEST_ROLE} \
		--github-token $(CI_TEST_TOKEN) \
		--github-app-pem-secret=${GITHUB_APP_PEM_SECRET} \
		--github-app-pem-secret-region=${GITHUB_APP_PEM_SECRET_REGION} \
		tests/test_lambdas.py \
		tests/test_runnerd_ready.py \
		tests/test_runnerd_checks.py \
		tests/test_module.py \
		tests/test_pool_runners.py \
		tests/test_upgrade_mode_off.py


# pip install -U: a self-hosted runner keeps the packages of earlier runs, and without -U pip keeps any installed
# version the specifier allows. The kms case must run the newest infrahouse-core 1.x, whose runbook the docs show.
.PHONY: bootstrap
bootstrap: install-hooks ## bootstrap the development environment
	pip install -U "pip ~= 26.0"
	pip install -U "setuptools ~= 82.0"
	pip install -U -r requirements.txt

.PHONY: clean
clean: ## clean the repo from cruft
	rm -rf .pytest_cache
	find . -name '.terraform' -exec rm -fr {} +
	find . -name '.terraform.lock.hcl' -exec rm {} +

.PHONY: fmt
fmt: format

.PHONY: format
format:  ## Use terraform fmt to format all files in the repo
	@echo "Formatting terraform files"
	terraform fmt -recursive
	black tests \
		modules/runner_registration/lambda/main.py \
		modules/runner_deregistration/lambda/main.py \
		modules/record_metric/lambda/main.py

.PHONY: test-keep
test-keep:  ## Run a test and keep resources
	pytest -xvvs \
		--aws-region=${TEST_REGION} \
		--test-role-arn=${TEST_ROLE} \
		-k $(TEST_SELECTOR) \
		--github-token $(GITHUB_TOKEN) \
		--github-app-pem-secret=${GITHUB_APP_PEM_SECRET} \
		--github-app-pem-secret-region=${GITHUB_APP_PEM_SECRET_REGION} \
		--keep-after \
		tests/test_module.py tests/test_upgrade_mode_off.py 2>&1 | tee pytest-$(shell date +%Y%m%d-%H%M%S)-output.log

.PHONY: test-clean
test-clean:  ## Run a test and destroy resources
	pytest -xvvs \
		--aws-region=${TEST_REGION} \
		--test-role-arn=${TEST_ROLE} \
		--github-token $(GITHUB_TOKEN) \
		--github-app-pem-secret=${GITHUB_APP_PEM_SECRET} \
		--github-app-pem-secret-region=${GITHUB_APP_PEM_SECRET_REGION} \
		-k $(TEST_SELECTOR) \
		tests/test_module.py tests/test_upgrade_mode_off.py 2>&1 | tee pytest-$(shell date +%Y%m%d-%H%M%S)-output.log

# The image test_runnerd_mode's hosts boot, until a host makes its own slots (SEC-95, slice 5): see
# tests/runnerd_image/__init__.py. By hand only: neither the tests nor CI make it. COPY_FROM=<region> copies that
# region's image instead of building one.
REGION ?= $(TEST_REGION)
COPY_FROM ?=

.PHONY: runnerd-test-image
runnerd-test-image:  ## Make the image test_runnerd_mode boots, by hand, in REGION: about 35 minutes
	python -m tests.runnerd_image \
		--region=$(REGION) \
		--role-arn=$(TEST_ROLE) \
		$(if $(COPY_FROM),--copy-from=$(COPY_FROM))

.PHONY: test-migration-keep
test-migration-keep:  ## Run migration test and keep resources
	pytest -xvvs \
		--aws-region=${TEST_REGION} \
		--test-role-arn=${TEST_ROLE} \
		-k "token-noble-aws-6" \
		--github-token $(GITHUB_TOKEN) \
		--keep-after \
		tests/test_module_migration.py 2>&1 | tee pytest-$(shell date +%Y%m%d-%H%M%S)-output.log

.PHONY: test-migration-clean
test-migration-clean:  ## Run migration test and destroy resources
	pytest -xvvs \
		--aws-region=${TEST_REGION} \
		--test-role-arn=${TEST_ROLE} \
		--github-token $(GITHUB_TOKEN) \
		-k "token-noble-aws-6" \
		tests/test_module_migration.py 2>&1 | tee pytest-$(shell date +%Y%m%d-%H%M%S)-output.log

#		-k token-noble \

define BROWSER_PYSCRIPT
import os, webbrowser, sys

from urllib.request import pathname2url

webbrowser.open("file://" + pathname2url(os.path.abspath(sys.argv[1])))
endef
export BROWSER_PYSCRIPT

BROWSER := python -c "$$BROWSER_PYSCRIPT"

.PHONY: docs
docs: ## generate Sphinx HTML documentation, including API docs
	terraform-docs .

.PHONY: lint
lint:  ## Lint the module
	@echo "Check code style"
	black --check tests
	terraform fmt -check

# Internal function to handle version release
# Args: $(1) = major|minor|patch
define do_release
	@echo "Checking if git-cliff is installed..."
	@command -v git-cliff >/dev/null 2>&1 || { \
		echo ""; \
		echo "Error: git-cliff is not installed."; \
		echo ""; \
		echo "Please install it using one of the following methods:"; \
		echo ""; \
		echo "  Cargo (Rust):"; \
		echo "    cargo install git-cliff"; \
		echo ""; \
		echo "  Arch Linux:"; \
		echo "    pacman -S git-cliff"; \
		echo ""; \
		echo "  Homebrew (macOS/Linux):"; \
		echo "    brew install git-cliff"; \
		echo ""; \
		echo "  From binary (Linux/macOS/Windows):"; \
		echo "    https://github.com/orhun/git-cliff/releases"; \
		echo ""; \
		echo "For more installation options, see: https://git-cliff.org/docs/installation"; \
		echo ""; \
		exit 1; \
	}
	@echo "Checking if bumpversion is installed..."
	@command -v bumpversion >/dev/null 2>&1 || { \
		echo ""; \
		echo "Error: bumpversion is not installed."; \
		echo ""; \
		echo "Please install it using:"; \
		echo "  make bootstrap"; \
		echo ""; \
		exit 1; \
	}
	@BRANCH=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$BRANCH" != "main" ]; then \
		echo "Error: You must be on the 'main' branch to release."; \
		echo "Current branch: $$BRANCH"; \
		exit 1; \
	fi; \
	CURRENT=$$(grep ^current_version .bumpversion.cfg | head -1 | cut -d= -f2 | tr -d ' '); \
	echo "Current version: $$CURRENT"; \
	MAJOR=$$(echo $$CURRENT | cut -d. -f1); \
	MINOR=$$(echo $$CURRENT | cut -d. -f2); \
	PATCH=$$(echo $$CURRENT | cut -d. -f3); \
	if [ "$(1)" = "major" ]; then \
		NEW_VERSION=$$((MAJOR + 1)).0.0; \
	elif [ "$(1)" = "minor" ]; then \
		NEW_VERSION=$$MAJOR.$$((MINOR + 1)).0; \
	elif [ "$(1)" = "patch" ]; then \
		NEW_VERSION=$$MAJOR.$$MINOR.$$((PATCH + 1)); \
	fi; \
	echo "New version will be: $$NEW_VERSION"; \
	printf "Continue? (y/n) "; \
	read -r REPLY; \
	case "$$REPLY" in \
		[Yy]|[Yy][Ee][Ss]) \
			echo "Updating CHANGELOG.md with git-cliff..."; \
			git cliff --unreleased --tag $$NEW_VERSION --prepend CHANGELOG.md; \
			git add CHANGELOG.md; \
			git commit -m "chore: update CHANGELOG for $$NEW_VERSION"; \
			echo "Bumping version with bumpversion..."; \
			bumpversion --new-version $$NEW_VERSION --message "chore: bump version to {new_version}" patch; \
			echo ""; \
			echo "✓ Released version $$NEW_VERSION"; \
			echo ""; \
			echo "Next steps:"; \
			echo "  git push && git push --tags"; \
			;; \
		*) \
			echo "Release cancelled"; \
			;; \
	esac
endef

.PHONY: release-patch
release-patch: ## Release a patch version (x.x.PATCH)
	$(call do_release,patch)

.PHONY: release-minor
release-minor: ## Release a minor version (x.MINOR.0)
	$(call do_release,minor)

.PHONY: release-major
release-major: ## Release a major version (MAJOR.0.0)
	$(call do_release,major)
