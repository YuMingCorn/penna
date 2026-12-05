---
name: Where the model's prompt format is defined
description: Where to look up the exact prompt format the model was trained on
type: reference
---
Qwen3's chat template is the `chat_template` field in `tokenizer_config.json` on its Hugging Face page.
llama-server applies it only when started with `--jinja`.
tern keeps a pinned copy at `tern/templates/qwen3.jinja`; diff it against upstream after every model update.
