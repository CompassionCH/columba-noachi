# Tools and models track the latest release; each review records its versions

Claude Code, the Agent SDK, the plugins and the browser update automatically at least daily, and agents name models by alias (latest Sonnet, latest Opus), so a new model is used as soon as it ships (Noé, Spec round 3). This deliberately skips the usual pinning: tools improve faster than Columba's maintainers could bump them.

**Consequences:** two reviews of the same PR can differ because a tool changed in between; every review records the tool versions and model IDs it used. The proxy prices an unknown model as the most expensive known one until its price is added to the config. Turning off Claude Code's non-essential traffic also turns off its auto-update, so updates run as an explicit daily job.
