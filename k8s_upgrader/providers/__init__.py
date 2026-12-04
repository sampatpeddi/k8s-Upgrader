"""Cloud adapters are imported lazily so you only need the SDK of the cloud you use."""

CLOUDS = {"eks": "Amazon EKS", "gke": "Google GKE", "aks": "Azure AKS"}


def list_clusters(account):
    cloud = account["cloud"]
    if cloud == "eks":
        from .eks import list_clusters as f
    elif cloud == "gke":
        from .gke import list_clusters as f
    elif cloud == "aks":
        from .aks import list_clusters as f
    else:
        raise ValueError(f"Unknown cloud {cloud!r}")
    return f(account)


def get_provider(account, ref):
    cloud = account["cloud"]
    if cloud == "eks":
        from .eks import EksProvider as P
    elif cloud == "gke":
        from .gke import GkeProvider as P
    elif cloud == "aks":
        from .aks import AksProvider as P
    else:
        raise ValueError(f"Unknown cloud {cloud!r}")
    return P(account, ref)
