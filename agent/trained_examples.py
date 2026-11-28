"""Fit and use TF-IDF family centroids for the verified RTL training corpus
(covering 35 arithmetic/bit ops plus sequential counter, shift-register, popcount, async-reset, and FSM families).
"""
from collections import Counter, defaultdict
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import unicodedata

ROOT = Path(__file__).resolve().parents[1] / "training"
INDEX = ROOT / "artifacts/families.json"

# Common short descriptions which omit the operands used in the generated specifications.
ALIASES = {
    "sat_add": ("cộng bão hòa", "saturating add"),
    "sat_sub": ("trừ bão hòa", "saturating subtract"),
    "diff": ("hiệu tuyệt đối", "absolute difference"),
    "rol": ("xoay trái", "rotate left"),
    "ror": ("xoay phải", "rotate right"),
    "gray": ("nhị phân sang gray", "binary to gray"),
    "lsb": ("cô lập bit thấp nhất",),
    "onehot": ("kiểm tra one hot", "one hot detector"),
    "parity": ("kiểm tra chẵn lẻ", "xor reduction"),
    "mod_cnt": ("đếm thập phân", "modulo counter", "đếm từ 0 đến 9"),
    "updown_cnt": ("đếm lên xuống", "up down counter"),
    "serial_bit1": ("mỗi cạnh lên clk nhận một bit", "đếm tích lũy số bit 1"),
    "popcount": ("đếm số bit 1 song song", "đếm số bit 1 trong từ dữ liệu", "population count"),
    "sipo_reg": ("thanh ghi dịch nối tiếp sang song song", "serial to parallel"),
    "fsm_seq_1011": ("phát hiện chuỗi bit nối tiếp 1011", "chuỗi 1011"),
    "fsm_seq_101": ("phát hiện chuỗi bit nối tiếp 101", "chuỗi 101"),
    "vending_fsm": ("máy bán hàng", "máy bán nước", "vending machine", "thối tiền", "dispense"),
}


def words(text):
    text = re.sub(r"([a-zA-Zà-ỹÀ-ỸđĐ])(\d)", r"\1 \2", str(text))
    text = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    return re.findall(r"[a-z0-9]+", "".join(c for c in text if not unicodedata.combining(c)))


def features(text):
    terms = [t for t in words(text) if not t.isdigit()]
    return set(terms) | {" ".join(pair) for pair in zip(terms, terms[1:])}


def _extract_behavior_text(row):
    prompt = row["prompt"]
    if "; " in prompt and ". Ngõ ra" in prompt:
        return prompt.split("; ", 1)[1].split(". Ngõ ra", 1)[0]
    cleaned = prompt.replace(row["top"], " ")
    cleaned = re.sub(r"\b\d+\s*bit\b", " ", cleaned, flags=re.I)
    return cleaned


def fit():
    counts = defaultdict(Counter)
    sizes = Counter()
    prototypes = defaultdict(dict)
    by_width = defaultdict(dict)
    widths = defaultdict(set)

    for line in (ROOT / "data/train.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        family = row["family"]
        mode = row["mode"]
        w = row["width"]
        behavior = _extract_behavior_text(row)
        counts[family].update(features(behavior))
        sizes[family] += 1
        widths[family].add(w)
        by_width[f"{family}:{mode}"][str(w)] = {"id": row["top"], "rtl": row["rtl"]}
        if w == 8 or mode not in prototypes[family]:
            prototypes[family][mode] = {"id": row["top"], "rtl": row["rtl"]}

    df = Counter(t for count in counts.values() for t in count)
    centroids = {}
    for family, terms in counts.items():
        weights = {
            t: (n / sizes[family]) * math.log(len(counts) / df[t])
            for t, n in terms.items()
            if df[t] < len(counts) / 3
        }
        centroids[family] = weights

    INDEX.parent.mkdir(exist_ok=True, parents=True)
    INDEX.write_text(
        json.dumps(
            {
                "designs": sum(sizes.values()),
                "centroids": centroids,
                "examples": prototypes,
                "by_width": by_width,
                "widths": {k: sorted(v) for k, v in widths.items()},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


@lru_cache(maxsize=1)
def index():
    return json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {}


def example(spec, top, sequential=None):
    data = index()
    if not data:
        return None
    terms = features(spec)
    phrase = " " + " ".join(words(spec)) + " "
    ranked = []
    for family, weights in data["centroids"].items():
        matched = terms.intersection(weights)
        if not matched or max(weights[t] for t in matched) < 2.5:
            continue
        denom = sum(v * v for v in weights.values())
        if denom <= 0:
            continue
        score = sum(weights[t] ** 2 for t in matched) / denom
        if score >= 0.42:
            ranked.append((score, family))

    short_matches = [
        family
        for family, labels in ALIASES.items()
        if family in data["examples"]
        and any(" " + " ".join(words(label)) + " " in phrase for label in labels)
    ]
    if len(short_matches) == 1:
        family = short_matches[0]
    elif ranked:
        _, family = max(ranked)
    else:
        return None

    if sequential is False and family == "serial_bit1" and "popcount" in data["examples"]:
        family = "popcount"

    avail_modes = data["examples"].get(family, {})
    if not avail_modes:
        return None

    if sequential is False:
        if "comb" not in avail_modes:
            return None
        mode = "comb"
    elif sequential is True:
        non_comb = [m for m in avail_modes if m != "comb"]
        if not non_comb:
            return None
        mode = "enabled" if ("enabled" in avail_modes and {"enable", "en", "cho phep"}.intersection(terms)) else non_comb[0]
    else:
        mode = "comb"
        if {"clk", "clock", "thanh ghi", "canh len", "canh xuong", "dong bo", "bat dong bo"}.intersection(terms):
            mode = "enabled" if {"enable", "en", "cho phep"}.intersection(terms) else "reg"
        if mode not in avail_modes:
            mode = next(iter(avail_modes))

    proto = avail_modes[mode]
    match = re.search(r"\b(\d+)\s*[- ]?bit\b", spec, re.I)
    if match and family in data.get("widths", {}) and data["widths"][family]:
        requested = int(match.group(1))
        width = min(data["widths"][family], key=lambda w: abs(w - requested))
        exact = data.get("by_width", {}).get(f"{family}:{mode}", {}).get(str(width))
        if exact:
            proto = exact
        elif "parameter W=8)" in proto["rtl"]:
            name = f"rtl_{family}_{width}_{mode}"
            rtl = proto["rtl"].replace(proto["id"], name).replace("parameter W=8)", f"parameter W={width})")
            proto = {"id": name, "rtl": rtl}

    if proto["id"].lower() == top.lower():
        return None
    return proto


if __name__ == "__main__":
    fit()
