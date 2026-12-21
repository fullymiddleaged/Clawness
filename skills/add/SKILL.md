---
name: add
description: >
  Create a new Clawness rule from a natural language description.
  Describe what you want enforced and this will generate the YAML
  rule file with proper tags, triggers, and examples. Use when the user
  asks to add, write or enforce a coding rule or convention for this project.
argument-hint: "[what the rule should enforce]"
---

# Create a New Rule

Generate a Clawness rule from the user's description.

## Process

1. **Understand the intent** — The user describes a coding practice they
   want enforced. Parse their description for:
   - What domain this falls under (nextjs, react, python, etc.)
   - Whether it should be mandatory (always enforced) or ranked. Default to
     ranked: a mandatory rule loads on every prompt, must render under 500
     characters, and reads as absolute, so reserve it for what truly applies
     to every task.
   - The severity (error for "must do", warning for "should do", info for "consider")

2. **Generate the YAML** — Create a properly formatted rule:
   ```yaml
   id: DOMAIN-DESCRIPTIVE-NNN
   domain: detected_domain
   severity: error|warning|info
   tags: [relevant, search, keywords]
   triggers: [code, tokens, that, signal, relevance]
   when: Clear condition for when this rule applies.
   rule: >
     The actual instruction, written clearly and specifically, with its
     scope and the reason (a bare "never X" is read as absolute everywhere).
   violation: "Concrete example of what NOT to do"
   correct: "Concrete example of what TO do"
   ```

3. **Tags and triggers are critical** — These drive retrieval. Include:
   - The concepts involved (e.g., "caching", "auth", "state")
   - The code tokens someone would use (e.g., "useEffect", "fetch", "router")
   - The framework/library names (e.g., "nextjs", "prisma", "zod")

4. **Save the rule** — Show the user the YAML and confirm before writing it to
   `.clawness/rules/<domain>/<ID>.yml` in the project (create the folder if it is
   missing). Never write into the plugin's own `rules/` folder: it lives in the
   plugin cache, which every plugin update replaces.

5. **Test it** — Lint the file, then check a prompt it should match retrieves it:
   ```bash
   CLAW="${CLAUDE_PLUGIN_ROOT}/scripts/clawness-cli.sh"
   [ -f "$CLAW" ] || CLAW="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/clawness/clawness-cli.sh"
   bash "$CLAW" --rules-dir .clawness/rules lint
   bash "$CLAW" --rules-dir .clawness/rules query "<a prompt the rule should match>"
   ```
   The query ranks against the project's rules only; in a session the rule also
   competes with the built-in corpus. If neither path exists, start a fresh session.

## Example

User says: "Always use server actions for form mutations in Next.js"

→ Generates a rule with:
- domain: nextjs
- tags: [server-actions, forms, mutations, use-server]
- triggers: [form, submit, action, mutation, create, update, delete]
- Saves to the appropriate rules directory
