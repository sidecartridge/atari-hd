# Version from file
VERSION := $(shell cat version.txt)

## Tag this version (prefix with v -- the release workflow triggers
## on tags matching v[0-9]*).
.PHONY: tag
tag:
	git tag v$(VERSION) && git push origin v$(VERSION) && \
	echo "Tagged: v$(VERSION)"
