.PHONY: build test catalog run

IMAGE ?= printbuddy-mcp
VERSION ?= dev

# The daemon may not have buildx; the legacy builder handles every target.
DOCKER_BUILD = DOCKER_BUILDKIT=0 docker build

build:
	$(DOCKER_BUILD) --build-arg VERSION=$(VERSION) -t $(IMAGE):$(VERSION) .

# Ruff and pytest, run in the image's test stage against the generated catalog.
test:
	$(DOCKER_BUILD) --target test -t $(IMAGE):test .

# Copy the generated catalog out, to inspect it or to run the tests outside
# Docker (CATALOG_PATH=./catalog.json python -m pytest).
catalog:
	$(DOCKER_BUILD) --target base -t $(IMAGE):base .
	id=$$(docker create $(IMAGE):base) && docker cp $$id:/app/catalog.json ./catalog.json; docker container rm $$id >/dev/null

run: build
	docker run --rm -p 3000:3000 -e PRINTBUDDY_URL -e PRINTBUDDY_API_KEY $(IMAGE):$(VERSION)
