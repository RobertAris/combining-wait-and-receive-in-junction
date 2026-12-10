# pdfLaTeX writes all auxiliary files to a temporary build directory.
.PHONY: all wait-recv
all: wait-recv

export TZ := UTC
export FORCE_SOURCE_DATE := 1
export SOURCE_DATE_EPOCH := 1796515200

wait-recv: source_dir := ../report/dec03
wait-recv: manuscript := initial-project-updated-paper

wait-recv:
	@set -eu; out=$$(mktemp -d); trap 'rm -rf "$$out"' EXIT; \
	dest="$(CURDIR)/../../$@.pdf"; cd "$(source_dir)"; \
	for pass in 1 2; do \
	  pdflatex -halt-on-error -interaction=batchmode -output-directory="$$out" "$(manuscript).tex" || { cat "$$out/$(manuscript).log"; exit 1; }; \
	done; \
	cp "$$out/$(manuscript).pdf" "$$dest"
