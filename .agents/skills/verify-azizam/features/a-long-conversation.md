# A long conversation

A program talks to a model over ten turns: words, a picture, a call of one function and of two at once, their results, a fixed shape, a thought, a length limit and a stop word.

## Sub-features

- The same ten turns through Chat Completions, Responses, Anthropic Messages and Ollama Chat, by turns as a stream and whole.
- The engine gets the whole conversation, the functions with their shapes, the length limit, the shape and the stop word.
- The program gets the words, the thought, the functions with their arguments and numbers, the reason for the end, and the engine's own token counts.
- Responses: a stored answer can be read again, with what was asked, and continued by its number.
- Activity has one record for each request, with the right app, model and token counts, and with the label that the program gave. Usage counts the same requests.

## How to get to it (user POV)

Any chat program or agent with an App key. The owner opens Activity and Usage.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py a-long-conversation --evidence-dir artifacts/verify-azizam
```

Each turn goes on from the answer that the program really got. When a turn fails, the next one goes on from the planned answer, so that one fault doesn't hide the others.

## Gotchas and limits

The engine must be declared able to see pictures, and must be one that the gateway looks after: only there do the engine's own token counts reach the record. Nothing runs the functions. How well a real model sees, thinks or calls is outside this journey.
