"""
The real embedder with the product's own model, on the CPU (S-3.9, D46, D129).

Every other embedding test replaces the model, so a model that cannot load or
prompts that changed would pass them all. This one loads
``google/embeddinggemma-300m`` from a local directory and encodes a query and
a document.

``TEST_EMBEDDING_MODEL_DIR`` names the directory. Without it the test skips,
unless ``TEST_MODEL_REQUIRED=1`` (the ``end-to-end`` CI job) makes that a
failure. The job pins the revision and downloads the model; the test itself
never contacts the Hugging Face Hub.
"""

import os
from pathlib import Path

import numpy as np
import pytest

from sec_semantic_search.config.constants import EMBEDDING_DIMENSION
from sec_semantic_search.pipeline.embed import EmbeddingGenerator
from tests.unit.test_embed_prompts import GEMMA_PROMPTS

TEXT = "Our suppliers are concentrated in a few countries."


@pytest.fixture(scope="module")
def model_dir() -> Path:
    directory = os.environ.get("TEST_EMBEDDING_MODEL_DIR", "")
    if directory and Path(directory, "modules.json").is_file():
        return Path(directory)
    reason = f"no embedding model at TEST_EMBEDDING_MODEL_DIR={directory!r}"
    if os.environ.get("TEST_MODEL_REQUIRED") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture(scope="module")
def generator(model_dir: Path) -> EmbeddingGenerator:
    return EmbeddingGenerator(model_name=str(model_dir), device="cpu", batch_size=2)


@pytest.mark.decision("D46", "D129")
class TestRealModel:
    def test_encodes_a_query_and_a_document_with_their_prompts(self, generator):
        query = generator.embed_query(TEXT)
        document = generator.embed_texts([TEXT], show_progress=False)[0]

        for vector in (query, document):
            assert vector.shape == (EMBEDDING_DIMENSION,)
            assert np.isfinite(vector).all()
            assert np.linalg.norm(vector) == pytest.approx(1.0, abs=1e-3)

        # The same text, so only the prompts can make the two differ, and
        # each must equal a plain encode of the prompt followed by the text.
        assert float(query @ document) < 0.999
        prompted = generator.model.encode(
            [GEMMA_PROMPTS["query"] + TEXT, GEMMA_PROMPTS["document"] + TEXT],
            prompt="",
            convert_to_numpy=True,
        )
        assert float(query @ prompted[0]) == pytest.approx(1.0, abs=1e-3)
        assert float(document @ prompted[1]) == pytest.approx(1.0, abs=1e-3)

    def test_a_related_document_scores_above_an_unrelated_one(self, generator):
        query = generator.embed_query("supply chain risk")
        related, unrelated = generator.embed_texts(
            [TEXT, "The annual meeting takes place in the Hilton hotel."], show_progress=False
        )
        assert float(query @ related) > float(query @ unrelated)
