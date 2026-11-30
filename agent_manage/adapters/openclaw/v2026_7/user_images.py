"""Associate user image variants using the original transcript field positions."""
import re
from collections import Counter, defaultdict


def inline_image_positions(message):
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [str(i) for i, block in enumerate(content) if isinstance(block, dict) and block.get("type") == "image"]


def pair_images(message, media, claims):
    positions = inline_image_positions(message)
    if not positions:
        return {}
    previews = defaultdict(list)
    for i, claim in enumerate(claims):
        pointer = claim["pointer"]
        if (media[i].get("purpose") == "user_input" and media[i].get("mediaId") and claim["source"] == "base64"
                and len(pointer) >= 3 and pointer[0] == "content" and pointer[2:] in (["data"], ["source", "data"])):
            previews[pointer[1]].append(i)
    if not previews:
        return {}

    native = message["__openclaw"]
    has_facts = ("media" in message or any(key in native for key in (
        "media", "mediaImageBlockFactIndexes", "mediaImageLayout")))
    if not has_facts:
        return pair_legacy_image(message, media, claims, positions, previews)

    facts = native.get("mediaImageBlockFactIndexes")
    if not isinstance(facts, list):
        layout = native.get("mediaImageLayout")
        slots = layout.get("slots") if isinstance(layout, dict) else None
        facts = [slot.get("factIndex") for slot in slots
                 if isinstance(slot, dict) and slot.get("kind") == "inline"] if isinstance(slots, list) else []
    entries = native.get("media")
    root = ["__openclaw", "media"]
    if not isinstance(entries, list):
        entries, root = message.get("media"), ["media"]
    if not isinstance(entries, list) or len(positions) != len(facts):
        return {}

    counts = Counter(index for index in facts if type(index) is int and 0 <= index < len(entries))
    originals = defaultdict(dict)
    for i, claim in enumerate(claims):
        pointer = claim["pointer"]
        if (len(pointer) == len(root) + 2 and pointer[:-2] == root and pointer[-1] in {"url", "path"}
                and is_image_path(media[i], claim)):
            originals[pointer[-2]].setdefault(media[i]["mediaId"], i)

    pairs = {}
    for block, fact in zip(positions, facts):
        if type(fact) is not int or counts[fact] != 1:
            continue
        inline = previews.get(block, ())
        paths = originals.get(str(fact), {})
        if len(inline) == 1 and len(paths) == 1:
            pairs[inline[0]] = next(iter(paths.values()))
    return pairs


def is_image_path(ref, claim):
    return (claim["source"] == "path" and ref.get("purpose") == "user_input"
            and bool(ref.get("mediaId")) and ref.get("mimeType", "").startswith("image/"))


def pair_legacy_image(message, media, claims, positions, previews):
    source = message.get("MediaPath")
    if (len(positions) != 1 or not isinstance(source, str)
            or not re.search(r"(?:^media://inbound/|/media/inbound/)[^/]+$", source, re.I)
            or "MediaPaths" in message and message["MediaPaths"] != [source]):
        return {}
    inline = previews.get(positions[0], ())
    originals = [i for i, claim in enumerate(claims) if claim["pointer"] == ["MediaPath"]
                 and is_image_path(media[i], claim)]
    if len(inline) != 1 or len(originals) != 1:
        return {}
    preview, original = inline[0], originals[0]
    if any(i not in (preview, original) and (claim["pointer"] != ["MediaPaths", "0"]
            or not is_image_path(media[i], claim) or media[i]["mediaId"] != media[original]["mediaId"])
           for i, claim in enumerate(claims)):
        return {}
    return {preview: original}


def project_user_images(message, media, pending):
    by_params = {id(params): claims for params, claims in pending}
    claims = [by_params[id(ref["params"])] for ref in media]
    pairs = pair_images(message, media, claims)
    consumed = set(pairs.values())
    visible, preview_refs, identities = [], {}, set()
    for index, ref in enumerate(media):
        if index in consumed:
            continue
        original = media[pairs[index]] if index in pairs else ref
        digest = original.get("mediaId")
        identity = (digest, original.get("purpose"))
        if identity in identities:
            continue
        if digest:
            identities.add(identity)
        if index in pairs and ref["mediaId"] != digest:
            preview_refs[str(len(visible))] = ref
        visible.append(original)
    return visible, preview_refs
