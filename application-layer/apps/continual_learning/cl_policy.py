# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""cl_policy.py - the three-way rule that turns teacher boxes into a training decision.

Pure standard library, no I/O: the server, the round builder and the selftest all call it.

The teacher (the current weed model) runs at a LOW confidence floor (config_cl.CONF_FLOOR,
0.10) so the uncertain band is visible. Each image then gets exactly one decision:

    review    any box with LOW <= conf < HIGH, or a class id the model does not have.
              A human decides; training on it would either add a wrong box or teach a
              real plant as background.
    accept    at least one box with conf >= HIGH and nothing in the uncertain band.
              The label is the boxes >= HIGH.
    negative  no box with conf >= LOW. The label file is empty (a background image).
              Negatives are capped at CL_NEG_CAP_FRAC of a round's new images.

Boxes below LOW (but above the floor) count as background. Thresholds are inclusive at the
bottom: conf == HIGH is trusted, conf == LOW is uncertain.

A box is a dict: {"cls": int, "conf": float, "xywhn": [x, y, w, h]} (YOLO-normalised centre/size).
"""

ACCEPT = "accept"
NEGATIVE = "negative"
REVIEW = "review"
DECISIONS = (ACCEPT, NEGATIVE, REVIEW)

DEFAULT_CLASS_NAMES = {0: "Palmer amaranth", 1: "Corn"}


def _check_thresholds(high, low):
    if not (0.0 < low < high <= 1.0):
        raise ValueError("need 0 < low < high <= 1, got low={} high={}".format(low, high))


def classify(boxes, high=0.50, low=0.25, class_names=None):
    """-> (decision, kept_boxes, reason). kept_boxes is the label for accept, [] otherwise."""
    _check_thresholds(high, low)
    names = DEFAULT_CLASS_NAMES if class_names is None else class_names
    trusted = []
    uncertain = 0
    for box in boxes:
        conf = float(box["conf"])
        if not (0.0 <= conf <= 1.0):
            raise ValueError("confidence out of range: {}".format(conf))
        if int(box["cls"]) not in names:
            return REVIEW, [], "unknown class id {}".format(box["cls"])
        if conf >= high:
            trusted.append(box)
        elif conf >= low:
            uncertain += 1
    if uncertain:
        return REVIEW, [], "{} box(es) in [{:.2f}, {:.2f})".format(uncertain, low, high)
    if trusted:
        return ACCEPT, trusted, "{} box(es) >= {:.2f}".format(len(trusted), high)
    return NEGATIVE, [], "no box >= {:.2f}".format(low)


def yolo_label_text(boxes):
    """YOLO txt: one 'cls x y w h' line per box, normalised, 6 decimals. Empty for negatives."""
    lines = []
    for box in boxes:
        x, y, w, h = (float(v) for v in box["xywhn"])
        for v in (x, y, w, h):
            if not (0.0 <= v <= 1.0):
                raise ValueError("xywhn must be normalised to [0, 1], got {}".format(box["xywhn"]))
        lines.append("{:d} {:.6f} {:.6f} {:.6f} {:.6f}".format(int(box["cls"]), x, y, w, h))
    return "\n".join(lines) + ("\n" if lines else "")


def max_negatives(n_accept, cap_frac=0.10):
    """Largest number of negatives such that negatives <= cap_frac of (accepted + negatives)."""
    if not (0.0 <= cap_frac < 1.0):
        raise ValueError("cap_frac must be in [0, 1)")
    if n_accept <= 0:
        return 0
    # n_neg / (n_accept + n_neg) <= f  <=>  n_neg <= f * n_accept / (1 - f)
    return int((cap_frac * n_accept) / (1.0 - cap_frac) + 1e-9)


def select_for_round(records, cap_frac=0.10, limit_accepted=None):
    """Pick the images for one round from unconsumed records.

    records: iterable of dicts with at least 'sha256', 'decision', 'received_at'.
    Deterministic: oldest first (received_at, then sha256). Returns (accepted, negatives, counts).
    """
    ordered = sorted(records, key=lambda r: (float(r.get("received_at", 0.0)), r["sha256"]))
    accepted = [r for r in ordered if r.get("decision") == ACCEPT]
    if limit_accepted is not None:
        accepted = accepted[:int(limit_accepted)]
    negatives_all = [r for r in ordered if r.get("decision") == NEGATIVE]
    n_neg = min(len(negatives_all), max_negatives(len(accepted), cap_frac))
    negatives = negatives_all[:n_neg]
    counts = {
        "accepted": len(accepted),
        "negatives_used": len(negatives),
        "negatives_available": len(negatives_all),
        "negatives_over_cap": len(negatives_all) - len(negatives),
        "review": sum(1 for r in ordered if r.get("decision") == REVIEW),
        "unlabelled": sum(1 for r in ordered if r.get("decision") is None),
    }
    return accepted, negatives, counts


def data_yaml_text(class_names=None, path=".", train="images/train", val="images/val", extra=None):
    """data.yaml with the class order of best_weed.pt. Names are quoted ('Palmer amaranth' has a space).

    'path' is a placeholder: ultralytics resolves a relative path against its datasets_dir
    setting, not the cwd, so cl_train.py writes an absolute-path copy at train time.
    """
    names = DEFAULT_CLASS_NAMES if class_names is None else class_names
    keys = sorted(int(k) for k in names)
    if keys != list(range(len(keys))):
        raise ValueError("class ids must be 0..n-1, got {}".format(keys))
    lines = ["# written by continual_slice (cl_round.py); class order = best_weed.pt",
             "path: {}".format(path), "train: {}".format(train), "val: {}".format(val)]
    for key, value in sorted((extra or {}).items()):
        lines.append("{}: {}".format(key, value))
    lines.append("nc: {}".format(len(keys)))
    lines.append("names:")
    for k in keys:
        lines.append('  {}: "{}"'.format(k, str(names[k]).replace('"', '\\"')))
    return "\n".join(lines) + "\n"


def parse_data_yaml_names(text):
    """Read the names block back without PyYAML. Supports the mapping form written above and the
    list form (names: ['a', 'b']). -> {id: name}."""
    names = {}
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("names:"):
            continue
        rest = line[len("names:"):].strip()
        if rest.startswith("["):
            items = [s.strip().strip("'\"") for s in rest.strip("[]").split(",") if s.strip()]
            return dict(enumerate(items))
        for follow in lines[i + 1:]:
            if not follow.strip() or follow.lstrip().startswith("#"):
                continue
            if not follow.startswith((" ", "\t")):
                break                                   # next top-level key
            key, _, value = follow.strip().partition(":")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            names[int(key)] = value
        return names
    return names
