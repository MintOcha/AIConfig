---
name: engineering
description: Structured architectural analysis, engineering trade-off options, pushback on technical debt, and minimal clean implementation for non-trivial fixes or feature lists.
---

# ENGINEERING SKILL
Use this skill when explicitly requested, and when user provides a list of fixes to be completed on any script/project directory that is more complex than simple fixes.

When the user requests fixes, do the following steps in order:


E.g.) User request: to trigger a reset on every 429 request instead of every 5 minutes for an agentic proxy
1. Provide the user context on the existing architecture with diagrams and explain it carefully so the user can make an informed decision

E.g.) Agent: Your current architecture triggers refreshes through a centralised function triggerRefresh() which is called in 3 different places
1: The auto background 5 minute reset in background.py
2: When an authenticated requests hits the api in backend.py
3: After a manual reset is triggered

2. Provide the user with several engineering options, listing their pros and cons. Prioritise solutions that violate as little of the coding rules as possible, splits roles, uses modules and is the overall most elegant without hard coding edge cases. The most beautiful, reliable and maintainable solution works best. At this stage, outline several different cases the solution would have to address and invite the user to brainstorm.

E.g.) Agent: To implement this correctly, the code needs to address several cases elegantly.
1: Other error codes like internal server 500 can and cannot trigger a refresh. However, repeated error codes can lead to unnecessary refreshes we need to minimize.
2: The existing architecture currently has no listener code that runs per request. Doing so would need to introduce a new module and potentially create technical debt.

Here's what I would suggest:
1: Add it into the 429 error handler
Pros: Reuses as much of the existing modules as possible
Cons: Error handler script is now responsible for refreshes breaking the separation of roles
... (Provide more suggestions here)

Alternatively, if the technical debt created by following the user's request is terrible, or the user suggests something that doesn't play well or conflicts with existing modules, you may deny and re-suggest alternatives to prevent bad decisions from being made and the codebase from bloating several thousand lines for a minor feature.

E.g.) Your codebase currently has no way of knowing which requests are sent except for the 5 minute refresh, and I will not proceed with reducing the refresh time as it would either break other edge cases or lead to upstream provider rate limits. Furthermore, this will break upstream compatability with dependency (CLIProxyAPI) as requests are handled there. I would suggest you write an extension for that instead.

Or, if the feature really conflicts with existing codebase but is still a worthy add:
E.g.) If you would want to do this, I would suggest rewriting the flow to pass through a central requesthandler instead, which can minimize technical debt and provide a consistent way to handle edge case requests. This can then call a hook in our script containing triggerRefresh() to execute this cleanly, while cutting the amount of lines of code in the current codebase by ~500 lines. Do you want to do this instead?

3. Implement the suggested idea in the most elegant way possible with the minimum lines of code. In this stage, RAISE ANY CONCERNS OR DISSATISFACTIONS AUTOMATICALLY.

E.g.) You come across a "ErrorHandler" file that checks if "Usage request" is inside all requests every 5 seconds to raise an error. You notice that this is a very ugly design, since it breaks coding rules by making unnecessary calls, hard coding sample text, and oversteps module boundaries and actively worsens the codebase.

In this case, inform the user after the current edits are done and repeat step 1 for the new ineffiency. Your goal is not to blindly listen, but to create the best possible version of the codebase.

