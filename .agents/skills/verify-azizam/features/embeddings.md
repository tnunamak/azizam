# Embeddings

A program sends texts and gets one row of numbers for each, for a search by meaning.

## Sub-features

- One text, several texts in their order, and the short base64 form that the OpenAI library asks for.
- Both Ollama forms, `/api/embed` and `/api/embeddings`.
- The amount used and the record with the right app.
- A text that the engine finds too long, an unknown model and a missing text are refused with a reason, and the next request works.

## How to get to it (user POV)

`/openai/v1/embeddings`, `/ollama/api/embed`, `/ollama/api/embeddings` with an App key.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py embeddings --evidence-dir artifacts/verify-azizam
```

## Gotchas and limits

The stand-in derives the numbers from the text, so that a swapped or changed row shows. It says nothing about how good a real model is.
