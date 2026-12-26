"""Model references shared by every engine: ``provider/model`` with the catalog's provider key."""

# Used only when no provider is known for a model.
MANAGED_MODEL_PROVIDER = "unipay-fun"


def model_reference(provider, model):
    """Qualify a model id once; an id already carrying its provider stays as it is."""

    if not isinstance(provider, str) or not provider.strip() or model.lower().startswith(provider.lower() + "/"):
        return model
    return f"{provider}/{model}"


def model_references(ids, providers):
    """Map each id to its public reference."""

    return {i: model_reference(providers.get(i) or MANAGED_MODEL_PROVIDER, i) for i in ids}
