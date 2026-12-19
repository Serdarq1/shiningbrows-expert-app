"""Order matching single and package photos in the two-column catalog."""

PRODUCT_PAIRS = (
    ("Saç & Kaş Vitamini", "3+1 Shining Vitamin"),
    ("Hybrid Remover", "3+1 Shining Remover"),
    ("Brow Henna Dark", "3+1 Shining Henna Dark Brown"),
    ("Brow Henna Medium", "3+1 Shining Henna Medium Brown"),
    ("Brow Henna Light", "3+1 Shining Henna Light Brown"),
    ("Vitamin Home Serum", "5+1 Vitamin Home Serum"),
    ("Intensive Repairing Care Cream", "5+1 Intensive Repairing Care Cream"),
    ("Vitamin Hair Elixir", "5+1 Vitamin Hair Elixir"),
)
POSITIONS = {name: 2*i+j for i, pair in enumerate(PRODUCT_PAIRS) for j, name in enumerate(pair)}
PACKAGES = {package for _, package in PRODUCT_PAIRS}
