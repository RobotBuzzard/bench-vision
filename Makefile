# bench-vision — build and deployment workflow.
#
# Targets used in normal flow:
#   make rsync         push source to the Jetson under /opt/bench-vision
#   make venv          create / refresh the venv on the Jetson with
#                      --system-site-packages so python3-gi / gst-python
#                      are visible from inside.
#   make install       install systemd unit + reload daemon (one-time)
#   make restart       restart the running service
#   make logs          tail journalctl
#   make deploy        rsync + venv + restart  (everyday flow)
#
# JETSON_HOST and DEPLOY_USER override at the command line if needed.

JETSON_HOST ?= 192.168.1.91
DEPLOY_USER ?= bz
REMOTE_DIR  ?= /opt/bench-vision

SSH := ssh $(DEPLOY_USER)@$(JETSON_HOST)

.PHONY: help
help:
	@grep -E '^[a-zA-Z_-]+:.*?##' Makefile | awk -F ':.*?## ' '{printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

.PHONY: rsync
rsync: ## Push source to /opt/bench-vision (sudo for write access)
	$(SSH) 'sudo mkdir -p $(REMOTE_DIR) && sudo chown $(DEPLOY_USER):$(DEPLOY_USER) $(REMOTE_DIR)'
	rsync -avz --delete \
		--exclude '.git' \
		--exclude 'venv' \
		--exclude '__pycache__' \
		--exclude '.venv' \
		--exclude 'etc/bench-vision.env' \
		./ $(DEPLOY_USER)@$(JETSON_HOST):$(REMOTE_DIR)/

.PHONY: apt-deps
apt-deps: ## Install Jetson apt packages (one-time)
	$(SSH) 'sudo apt update && sudo apt install -y \
		python3-venv python3-pip \
		python3-gi python3-gst-1.0 \
		gstreamer1.0-tools gstreamer1.0-plugins-base \
		gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
		gstreamer1.0-plugins-ugly'

.PHONY: venv
venv: ## Create/refresh the venv (system-site-packages so gst-python is visible)
	$(SSH) 'cd $(REMOTE_DIR) && \
		[ -d venv ] || python3 -m venv --system-site-packages venv && \
		venv/bin/pip install --upgrade pip && \
		venv/bin/pip install -r requirements.txt'

.PHONY: install
install: ## Install systemd unit + reload (one-time)
	$(SSH) 'sudo install -m 0644 $(REMOTE_DIR)/systemd/bench-vision.service \
			/etc/systemd/system/bench-vision.service && \
		sudo systemctl daemon-reload && \
		sudo systemctl enable bench-vision'
	@echo "Now: copy etc/bench-vision.env.example to /etc/bench-vision.env on the Jetson, fill in MQTT_PASS, then 'make restart'."

.PHONY: env-template
env-template: ## Print the template path for the operator to copy
	@echo "On the Jetson: sudo cp $(REMOTE_DIR)/etc/bench-vision.env.example /etc/bench-vision.env"
	@echo "Then: sudo chmod 0600 /etc/bench-vision.env && sudo \$$EDITOR /etc/bench-vision.env"

.PHONY: restart
restart: ## Restart the service
	$(SSH) 'sudo systemctl restart bench-vision'
	@sleep 1
	@$(SSH) 'systemctl is-active bench-vision; sudo journalctl -u bench-vision -n 10 --no-pager'

.PHONY: logs
logs: ## Follow journalctl
	$(SSH) 'sudo journalctl -u bench-vision -f --no-pager'

.PHONY: status
status: ## Show systemd status
	$(SSH) 'systemctl status bench-vision --no-pager'

.PHONY: deploy
deploy: rsync venv restart ## Everyday push: rsync + venv refresh + restart
