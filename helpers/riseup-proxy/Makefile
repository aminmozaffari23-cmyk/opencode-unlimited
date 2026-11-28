PREFIX ?= $(CURDIR)/bin
GO ?= go

.PHONY: all build test clean install prebuilt

all: build

build:
	./build.sh --prefix "$(PREFIX)"

test:
	$(GO) test ./...
	python3 ../../tests/t108_riseup_proxy_helper.py

install:
	./build.sh --prefix "$(DESTDIR)$(PREFIX)"

prebuilt:
	@test -n "$(URL)" || { echo "usage: make prebuilt URL=... SHA256=..." >&2; exit 2; }
	@test -n "$(SHA256)" || { echo "make prebuilt needs SHA256" >&2; exit 2; }
	./build.sh --prefix "$(PREFIX)" --prebuilt "$(URL)" --sha256 "$(SHA256)"

clean:
	./build.sh --clean
