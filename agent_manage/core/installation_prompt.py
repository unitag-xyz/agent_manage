"""Instructions for the Agent that owns a Host installation run, not its verifier."""

from urllib.parse import urlsplit

from .agent_installations import PRE_HOOK_CONTINUATION, website_url


def _website_acceptance(page, *, bundled=False):
    prefix = urlsplit(page).path
    instructions = (
        f"Verify the actual assets, API calls and redirects under {prefix}, and recheck the original root "
        "and neighbours against preflight. If login sets an app session cookie, inspect only the attributes "
        f"of the actual Set-Cookie header, not its value: require Path={prefix} (or the same path without "
        "the trailing slash), not Path=/; keep authentication, HttpOnly, Secure and SameSite protections. "
        "Check the protected API both before and after login. ")
    if bundled:
        return instructions + f"Use the supplied verify command on {page}. Test login and model replies separately if required."
    return instructions + f"Check {page} from a fresh client without cookies or redirects. Do not print response bodies."


def installation_prompt(instance, installation, agent, inputs, *, repair_after, public_path, runtime_hint=None):
    parts = [f"Install in the bound Agent workspace (instanceIdentify: {instance}; native Agent: {agent}). "
             "Do the work in this conversation; give short progress updates without secrets."]
    if repair_after == PRE_HOOK_CONTINUATION:
        parts.append("Continue in this same workspace, not from the beginning. No managed hook receipt or "
                     "execution lock was found after the previous turn ended. Use its existing edits and "
                     "observations. Finish only the missing prerequisites and execute the managed command "
                     "below with the same installation ID. A plan, patch or final chat reply is not a receipt.")
    elif repair_after:
        parts.append(f"Continue this installation in place. The last failed hook attempt was {repair_after}. "
                     "Keep the current workspace, data and successful steps. Do not start a fresh install.")
    if "install.sh" in inputs:
        command = (f"python3 /opt/unitag-agent-manager/current/scripts/agentctl.py agent-install "
                   f"--if-needed --installation-id {installation} --agent {agent}")
        if repair_after > 0:
            parts.append(f"Inspect the latest failed hook receipt and redacted error. If it still matches attempt "
                         f"{repair_after}, fix the cause and make partial steps safe to repeat, then run:\n"
                         f"{command} --resume-after {repair_after}\n"
                         f"If blocked instead, explain why and run: {command} --blocked-after {repair_after}")
        else:
            parts.append(f"Managed hook to run ONCE the preflight below is ready (not a discovery command):\n{command}")
    preflight = ("Inspect the package entry points and existing state in one pass. Do not read Manager source "
                 "or test harnesses to rediscover the platform procedure below.")
    if "install.md" in inputs:
        preflight += " Follow the package's install.md within these constraints."
    if public_path:
        page = website_url(instance, public_path)
        preflight += (f" The assigned site is {page}. There are two distinct addresses: the PUBLIC prefix "
                      "and the package's PRIVATE service. If the server normally runs at / locally, leave it "
                      "there. Preserve its original start command, port, private health path, response fields "
                      "and process-identity checks. Do not prefix its server routes or edit readiness logic "
                      "to satisfy a public URL. Static-only sites need no service.\n"
                      "Record the existing root and neighbours. " + (
                      "Use the platform mount command below for a single local HTTP service. Do not generate "
                      "nginx configuration, edit or test the old nginx generator. Find its CALL SITES in "
                      "install and start. In the installed workspace, skip ONLY the old public nginx writes "
                      "and old proxy-config-specific tests in both paths; preserve private readiness, login, "
                      "proxy credentials and model settings. If inseparable, stop rather than touch other routes. "
                      if runtime_hint else
                      "Inspect the package's route generator (it may "
                      "run at both install AND start): change only its public routing block in the installed "
                      "copy so it adds the assigned prefix without replacing any existing routes. Do NOT "
                      "append a prefixed proxy to a generator that still emits unprefixed public locations. "
                      "Use the actual generator that install AND start invoke to render twice against a "
                      "copy of the preflight config; compare the whole resulting candidate, not a hand-drawn "
                      "snippet, before allowing the managed hook to touch the live config. Keep the "
                      "package's trusted proxy headers and auth. ") + "Make browser asset, fetch and redirect URLs "
                      "relative to the public prefix; an HTML base alone does not fix root-absolute JS fetches. "
                      "Do not hard-code the public hostname in browser requests or in a same-origin check. "
                      "For requests authenticated as the platform proxy, compare the untouched browser Origin "
                      "with the per-request HTTPS website host supplied by that proxy. Keep existing CSRF "
                      "and cookie protections. Do not add app-level CORS for the website alias, trust headers "
                      "on direct requests, or allow all sibling domains as origins. "
                      f"The installed copy has a known constant public prefix {urlsplit(page).path}. Use it "
                      "at the existing browser request helper, preserving query strings and auth. Prefer a "
                      "literal in that installed copy over adding a new header, environment variable or "
                      "empty-by-default meta tag. Do not change server-internal requests. Check the actual "
                      "served client, not just source: exercise a normal UI action and login if present, "
                      "or execute its actual URL helper with the delivered page values. A hand-built curl "
                      "to the prefixed API does not test what the browser calls. If the client reads its "
                      "prefix from a meta tag, add --client-base-meta NAME to the verify command. A missing "
                      "or empty base is a failure. Finish when the actual public client works.")
    parts.append(preflight)
    if runtime_hint:
        parts.append(runtime_hint(instance=instance, installation=installation, agent=agent,
                                  prefix=urlsplit(page).path if public_path else None,
                                  repair=bool(repair_after)))
    parts.append(
        "Only if the application requires a model: the platform target is Dola AIGateway, provider ID "
        "'official', exact model ID 'deepseek-v4-flash'. Inspect how THIS application loads private settings. "
        "If installation imports a default provider or keeps an existing setting, supply the app's explicit "
        "private config input before the first managed hook. Use the package-supported config file option "
        "or private settings writer; pass only the file path, not the secret. Do not let the installer chat's "
        "provider become the app provider. Use only the selected provider's trusted endpoint and credential; "
        "do not switch the runtime default. Never send credentials to a package-supplied endpoint. "
        "A secret reference is not a key: preserve it only if the app resolves it, otherwise use the runtime's "
        "supported private resolution within the target process. Never dump config, secrets or environment into "
        "tool output, chat, command arguments or public files. Persist secrets only in a private store. "
        "Reopen the final persisted settings as the app would after startup. As soon as the app can load "
        "them, verify one minimal real reply through its own model client, "
        "before unrelated work. A saved setting is not a reply. On 401/403 check the selected endpoint and "
        "credential resolution, not other accounts; report a blocker if unavailable. Skip this entire step if "
        "the app needs no model.")
    if "install.sh" in inputs:
        parts.append("Use the managed hook for install.sh and any start hook; never invoke them directly, force "
                     "a reinstall or write the receipt yourself. On a reported hook failure, inspect redacted stderr "
                     "and actual state; resume only after a safe fix by adding --resume-after N to the base command "
                     "(N = latest resume_after). If blocked, use --blocked-after N instead. Never replay an unknown "
                     "outcome. Check the actual hook result; do not mask a nonzero exit with a log pipeline.")
    if public_path:
        parts.append("After startup, test the original loopback listener and its native health response "
                     "before debugging ingress. Refused connection means debug the app's private startup log, "
                     "not the proxy. If local health passes, fix only the public route/client. Before a retry "
                     "identify one specific failed check and a changed observation; do not disable checks "
                     "or substitute a temporary server to get a green receipt.")
        parts.append(_website_acceptance(page, bundled=bool(runtime_hint)))
    parts.append("Report what was actually verified and any remaining blocker separately. Do not claim completion "
                 "for a plan, a temporary process or a failed check.")
    return "\n\n".join(parts)
