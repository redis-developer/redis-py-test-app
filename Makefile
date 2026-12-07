# Redis Python Test App - Makefile
.PHONY: help install-python311 install-deps-venv test test-connection build clean

# Default target
help:
	@echo "Redis Python Test App - Available Commands:"
	@echo ""
	@echo "🚀 Development Commands:"
	@echo "  make install-python311  - Install Python 3.11 (apt, dnf or Homebrew)"
	@echo "  make install-deps-venv - Create virtual environment and install dependencies"
	@echo "  make test          - Run basic test (60 seconds)"
	@echo "  make test-connection - Test Redis connection"
	@echo ""
	@echo "🏗️  Build Commands:"
	@echo "  make build         - Build Docker image"
	@echo ""
	@echo "🧹 Cleanup Commands:"
	@echo "  make clean         - Clean up Python cache and virtual environment"
	@echo ""
	@echo "📋 Prerequisites:"
	@echo "  • Python 3.11+ installed (required by redis-py master)"
	@echo "  • Run 'make install-python311' to install Python 3.11"
	@echo "  • Run 'make install-deps-venv' to set up virtual environment"
	@echo "  • Redis Metrics Stack must be running (separate repository)"
	@echo "  • Redis accessible at localhost:6379"
	@echo "  • OpenTelemetry Collector at localhost:4317"

# Application variables
APP_NAME ?= redis-py-test-app
IMAGE_TAG ?= latest

# Prefix for commands that need root; empty when make already runs as root
SUDO ?= $(shell [ "$$(id -u)" = 0 ] || echo sudo)

#==============================================================================
# Development Commands
#==============================================================================

install-python311: ## Install Python 3.11 (apt, dnf or Homebrew)
	@echo "🐍 Installing Python 3.11..."
	@set -e; \
	if command -v python3.11 >/dev/null 2>&1 && python3.11 -c 'import ensurepip' >/dev/null 2>&1; then \
		echo "✓ Python 3.11 already installed"; \
	elif command -v apt-get >/dev/null 2>&1; then \
		echo "📦 Installing Python 3.11 and required packages with apt..."; \
		$(SUDO) apt-get update; \
		if ! apt-cache policy python3.11-venv | grep -Eq 'Candidate: 3\.11\.[0-9]+-'; then \
			if ! grep -qx 'ID=ubuntu' /etc/os-release 2>/dev/null; then \
				echo "❌ This release has no Python 3.11 package. Install Python 3.11 manually."; \
				exit 1; \
			fi; \
			echo "📦 This Ubuntu release has no final Python 3.11 package, adding the deadsnakes PPA..."; \
			$(SUDO) env DEBIAN_FRONTEND=noninteractive apt-get install -y software-properties-common gpg-agent; \
			$(SUDO) add-apt-repository -y ppa:deadsnakes/ppa; \
		fi; \
		$(SUDO) env DEBIAN_FRONTEND=noninteractive apt-get install -y python3.11 python3.11-venv python3.11-dev; \
		echo "✅ Python 3.11 installation complete"; \
	elif command -v dnf >/dev/null 2>&1; then \
		echo "📦 Installing Python 3.11 with dnf..."; \
		$(SUDO) dnf install -y python3.11 python3.11-devel; \
		echo "✅ Python 3.11 installation complete"; \
	elif command -v brew >/dev/null 2>&1; then \
		echo "📦 Installing Python 3.11 with Homebrew..."; \
		brew install python@3.11; \
		echo "✅ Python 3.11 installation complete"; \
	else \
		echo "❌ No supported package manager (apt, dnf, brew). Install Python 3.11 manually."; \
		exit 1; \
	fi; \
	python3.11 --version

install-deps-venv: ## Create virtual environment and install dependencies
	@echo "📦 Setting up Python virtual environment..."
	@if [ -d "venv" ] && ! ./venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then \
		echo "🔧 Existing virtual environment is not Python 3.11+, recreating it..."; \
		rm -rf venv; \
	fi
	@if [ ! -d "venv" ]; then \
		echo "🔧 Creating virtual environment with Python 3.11..."; \
		if command -v python3.11 >/dev/null 2>&1; then \
			python3.11 -m venv venv; \
		else \
			echo "❌ Python 3.11 not found. Run 'make install-python311' first."; \
			exit 1; \
		fi; \
	else \
		echo "✓ Virtual environment already exists"; \
	fi
	@echo "📦 Ensuring pip is available in virtual environment..."
	@if [ ! -f "./venv/bin/pip" ]; then \
		echo "🔧 Pip not found, bootstrapping pip in virtual environment..."; \
		./venv/bin/python -m ensurepip --upgrade || { \
			echo "❌ Failed to bootstrap pip. Recreating virtual environment..."; \
			rm -rf venv; \
			python3.11 -m venv venv --system-site-packages; \
			./venv/bin/python -m ensurepip --upgrade; \
		}; \
	fi
	@echo "📦 Installing dependencies in virtual environment..."
	@echo "🔧 Clearing pip cache (if supported)..."
	@./venv/bin/python -m pip cache purge 2>/dev/null || echo "ℹ️  Cache purge not supported, continuing..."
	./venv/bin/python -m pip install --no-cache-dir --index-url https://pypi.org/simple/ --upgrade pip
	./venv/bin/python -m pip install --no-cache-dir --index-url https://pypi.org/simple/ -r requirements.txt
	@echo "✅ Virtual environment setup complete"
	@echo ""
	@echo "💡 To activate the virtual environment, run:"
	@echo "   source venv/bin/activate"

test-connection: ## Test Redis connection
	@echo "🔍 Testing Redis connection..."
	@if [ -d "venv" ]; then \
		./venv/bin/python main.py test-connection; \
	else \
		echo "❌ Virtual environment not found. Run 'make install-deps-venv' first."; \
		exit 1; \
	fi
	@echo "✅ Connection test complete"

test: ## Run basic test (60 seconds)
	@echo "🧪 Running basic test..."
	@if [ -d "venv" ]; then \
		./venv/bin/python main.py run --workload-profile basic_rw --duration 60; \
	else \
		echo "❌ Virtual environment not found. Run 'make install-deps-venv' first."; \
		exit 1; \
	fi
	@echo "✅ Test complete"
#==============================================================================
# Build Commands
#==============================================================================

build: ## Build Docker image
	@echo "🏗️  Building Python app image..."
	docker build -t $(APP_NAME):$(IMAGE_TAG) .
	@echo "✅ Build complete"

#==============================================================================
# Cleanup Commands
#==============================================================================

clean: ## Clean up Python cache and virtual environment
	@echo "🧹 Cleaning up Python environment..."
	rm -rf __pycache__/
	rm -rf *.pyc
	rm -rf .pytest_cache/
	rm -rf venv/
	@echo "✅ Cleanup complete"
