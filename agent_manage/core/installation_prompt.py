"""Instructions for the Agent that owns a Host installation run, not its verifier."""

from urllib.parse import urlsplit

from .agent_installations import PRE_HOOK_CONTINUATION, website_url


def installation_prompt(instance, installation, agent, inputs, *, repair_after, public_path, runtime_hint=None,
                        hook_hint=None):
    parts = [f"Install in the bound Agent workspace (instanceIdentify: {instance}; "
             f"installationId: {installation}; native Agent: {agent}"
             + (f"; publicPath: {urlsplit(website_url(instance, public_path)).path}" if public_path else "")
             + ")."]
    if "install.md" in inputs:
        parts.append("First read only the bound workspace's root install.md. Follow its bundled installer once. "
                     "No exploratory reads or extra checks. Platform commands below are fallback steps only.")
    if repair_after == PRE_HOOK_CONTINUATION:
        parts.append("No managed hook receipt or execution lock was found. Continue in this workspace "
                     "from the first unfinished step; do not repeat completed work.")
    elif repair_after > 0:
        parts.append(f"Hook attempt {repair_after} failed. Read its redacted error and fix only that step "
                     "in this workspace; preserve completed work and data.")
    parts.append("Only if the application requires a model, use its documented private setup. Keep chat defaults. "
                 "No login disclosure or paid test calls.")
    parts.append("Compatibility fallback only if the package has no app-model setup: configure Dola AIGateway "
                 "provider 'official', exact model 'deepseek-v4-flash', via the app's supported private input "
                 "before the hook. Never send keys to package URLs.")
    if hook_hint:
        parts.append(hook_hint(inputs, repair_after))
    elif "install.sh" in inputs:
        command = (f"python3 /opt/unitag-agent-manager/current/scripts/agentctl.py agent-install "
                   f"--if-needed --installation-id {installation} --agent {agent}")
        if repair_after > 0:
            parts.append(f"After fixing that specific failure, resume only its matching receipt:\n"
                         f"{command} --resume-after {repair_after}\n"
                         f"If it cannot be fixed safely: {command} --blocked-after {repair_after}")
        else:
            parts.append(f"After documented prerequisites, run the managed install/start hook once:\n{command}")
        parts.append("Never run the hook scripts directly or repeat an invocation with an unknown outcome.")
    if public_path:
        page = website_url(instance, public_path)
        parts.append(f"Deliver {page}. Preserve the root, neighbouring sites and access controls. "
                     "Do not fabricate a legacy nonce or proof file; the host verifies delivery.")
    if runtime_hint:
        parts.append(runtime_hint(instance=instance, installation=installation, agent=agent,
                                  prefix=urlsplit(page).path if public_path else None, repair=repair_after))
    parts.append("On successful completion report the URL (or success without a website) and end the turn. "
                 "Do not repeat probes, read login files or write memory. Diagnose only a specific failure. "
                 "Never replay unknown outcomes.")
    return "\n\n".join(parts)
