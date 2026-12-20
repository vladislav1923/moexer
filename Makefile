.PHONY: update_prices test

update_prices:
	uv run python -m src.update_prices

test:
	uv run pytest
