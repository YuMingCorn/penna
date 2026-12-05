# memory_eval: gold-labelled recall corpus for penna
memories/ holds 48 memory files for one fictional bilingual Taiwanese developer (the tern agent harness, a team of 3), with the MEMORY.md index inside it. queries.jsonl holds 60 queries, asked on 2026-12-05.
Relevance: a memory is gold only if it would change what the agent does or says for that query; a shared topic is not enough. Leave-one-out test: if dropping the memory would not change the agent's action, it is not gold. Each query has 0-3 gold files.
Tool usage notes (the four reference_tool-*.md files) are never gold when their tool is in recent_tools. Behavior rules that warn about a tool (feedback_no-foreground-servers.md) are not usage notes and stay eligible.
A negation in the query removes a memory only when it rules out that memory's subject; a memory that still adds facts stays gold. Each note names the rejected twin or tool note.
Types: user 10, feedback 16, project 12, reference 10 (3 under team/); 24 in Traditional Chinese, 24 in English.
Categories, dev/heldout: direct 6/2, paraphrase 6/2, cross_language 6/2, negation 6/2, none 5/2, tool_doc_exclusion 5/2, multi 5/2, near_duplicate 6/1.
Split: 45 dev, 15 heldout.
