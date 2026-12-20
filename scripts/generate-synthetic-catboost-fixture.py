#!/usr/bin/env python3
"""Build the Java categorical scorer fixture from synthetic categories.

Run with the repository's locked Python dependencies to regenerate the model.
Each category below is paired with a label and repeated to train a small
categorical classifier.
"""

from pathlib import Path

from catboost import CatBoostClassifier, Pool


def main() -> None:
    categories = [("a0", 0), ("a1", 1), ("a2", 0), ("a3", 1), ("true", 1)] * 8
    model = CatBoostClassifier(
        iterations=8,
        depth=2,
        one_hot_max_size=5,
        random_seed=0,
        thread_count=1,
        allow_writing_files=False,
        verbose=False,
        metadata={"fixture_source": "scripts/generate-synthetic-catboost-fixture.py"},
    )
    model.fit(
        Pool(
            [[value] for value, _ in categories],
            label=[label for _, label in categories],
            cat_features=[0],
            feature_names=["example_category"],
        )
    )

    metadata = model.get_metadata()
    for key in ("catboost_version_info", "model_guid", "train_finish_time"):
        del metadata[key]

    root = Path(__file__).resolve().parents[1]
    model.save_model(root / "hotvect-catboost/src/test/resources/com/hotvect/catboost/categorical_example_model.bin")


if __name__ == "__main__":
    main()
