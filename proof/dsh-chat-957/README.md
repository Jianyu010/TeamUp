# Throwaway proof for #957: one TeamUp process per DSH chat

This is the throwaway code behind the two proofs on issue #957. It is not product code.

- `teamup-dsh-chat/` is a prototype of TeamUp's DSH plugin: one `teamup-mcp` process per live chat,
  mounted in that chat's own scope, with `TEAMUP_DSH_SESSION` written from the chat's own agent,
  and a guard that refuses any TeamUp tool that does not resolve to such a process. It carries the
  official MCP client library, `@modelcontextprotocol/client` 2.2.0, as its own dependency.
- `proof-harness/` creates chats in a throwaway DSH profile, waits for the per-chat processes,
  issues TeamUp tool calls as each chat through `ctx.tools.execute`, closes a chat and records what
  the plugin observed. No model is involved.
- `driver.py` starts a temporary TeamUp Server and Client with test accounts, packs and installs the
  plugin into a throwaway DSH profile with the bundled `dsh` command line, boots that profile twice
  (first run and restart) and prints the results.

Nothing here holds a key, a token, a session ID or a chat's content: the driver creates the temporary
Client configuration at run time in a temporary directory, and the plugin's trace goes to a file under
`/tmp`.

To run it, from the repository root, with a Python that has the repository's test dependencies:

```sh
python proof/dsh-chat-957/driver.py
```

The plugin must be installed from its packed tarball (`pnpm pack`, then
`dsh plugin --profile <name> add <tarball>`); a directory link does not install its dependencies.
The two proofs and their results are on issue #957.
