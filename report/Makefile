.PHONY: all wait-recv
all: wait-recv

export TZ := UTC
export FORCE_SOURCE_DATE := 1
export SOURCE_DATE_EPOCH := 1797116400

wait-recv:
	@set -eu; out=$$(mktemp -d); trap 'rm -rf "$$out"' EXIT; \
	for pass in 1 2; do \
	  pdflatex -halt-on-error -interaction=batchmode -output-directory="$$out" wait-recv.tex || { cat "$$out/wait-recv.log"; exit 1; }; \
	done; \
	cp "$$out/wait-recv.pdf" wait-recv.pdf
