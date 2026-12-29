# Embeddings

A program sends texts and gets one row of numbers for each, for a search by meaning.

## Sub-features

- One text, several texts in their order, and the short base64 form that the OpenAI library asks for. The engine receives exactly the texts that were asked, in order, under its own name for the model.
- Both Ollama forms, `/api/embed` and `/api/embeddings`.
- The amount used and the record with the right app. The same request is looked for in Activity, Usage, the receipt's address and the app's request list, and every place names the same model, app and cost. The list of models holds exactly the models this gateway offers, no extra entry.
- A text that is too long gets `context_length_exceeded` and the gateway's own explanation. An unknown model and a missing text are refused with a reason, and the next request works.

## How to get to it (user POV)

`/openai/v1/embeddings`, `/ollama/api/embed`, `/ollama/api/embeddings` with an App key.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py embeddings --evidence-dir artifacts/verify-azizam
```

## Gotchas and limits

The stand-in derives the numbers from the text, so that a swapped or changed row shows. It says nothing about how good a real model is.
