"""PDI clássico: remoção opcional de ruído seguida de realce da cena.

O operador escolhe as duas camadas. O computador não interpreta a cena nem
controla os motores. Todos os filtros recebem somente o frame atual.
"""

from dataclasses import dataclass, field

import cv2
import numpy as np


BASE_MODES = ("original", "baixa_luz", "contraste", "marcadores")
NOISE_MODES = ("nenhum", "sal_pimenta", "listras", "estatico")
MODES = BASE_MODES  # atalhos existentes do console
MODE_NAMES = {
    "original": "Sem realce",
    "baixa_luz": "Baixa luz",
    "contraste": "Contraste local",
    "marcadores": "Marcadores",
}
NOISE_NAMES = {
    "nenhum": "Sem filtro",
    "sal_pimenta": "Sal e pimenta",
    "listras": "Listras (FFT)",
    "estatico": "Estático",
}

BASE_PARAMETER_SPECS = {
    "original": (),
    "baixa_luz": (("gamma", 0.25, 1.50, 0.05), ("clahe_clip", 1.0, 6.0, 0.25)),
    "contraste": (("contrast_clip", 1.0, 6.0, 0.25), ("clahe_tiles", 2, 12, 1)),
    "marcadores": (("marker_threshold", 10, 70, 2), ("marker_min_area", 6, 80, 2)),
}
NOISE_PARAMETER_SPECS = {
    "nenhum": (),
    "sal_pimenta": (("median_kernel", 3, 7, 2), ("impulse_threshold", 20, 100, 5)),
    "listras": (("notch_radius", 2, 10, 1), ("notch_pairs", 1, 4, 1)),
    "estatico": (("static_strength", 4, 25, 1), ("static_search", 7, 15, 2)),
}


@dataclass
class ProcessingSettings:
    mode: str = "original"
    noise_mode: str = "nenhum"
    focus: str = "base"  # camada cujo par de controles deslizantes está visível
    gamma: float = 0.60
    clahe_clip: float = 2.0
    contrast_clip: float = 2.0
    clahe_tiles: int = 8
    median_kernel: int = 5
    impulse_threshold: int = 35
    notch_radius: int = 4
    notch_pairs: int = 3
    static_strength: int = 10
    static_search: int = 7
    marker_threshold: int = 25
    marker_min_area: int = 14  # área mínima de cada ponta (tampa/base) em px
    marker_roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    marked_objects: list[tuple[float, float]] = field(default_factory=list)
    mirror: bool = False

    def parameter_specs(self):
        if self.focus == "base":
            return BASE_PARAMETER_SPECS[self.mode]
        if self.focus == "noise":
            return NOISE_PARAMETER_SPECS[self.noise_mode]
        raise ValueError(f"camada de ajuste inválida: {self.focus}")

    def reset_current_mode(self):
        """Restaura só os controles da camada em foco."""
        defaults = ProcessingSettings()
        for attribute, _, _, _ in self.parameter_specs():
            setattr(self, attribute, getattr(defaults, attribute))
        if self.focus == "base" and self.mode == "marcadores":
            self.marker_roi = defaults.marker_roi
            self.marked_objects.clear()

    def parameter_ratio(self, parameter: int):
        attribute, minimum, maximum, _ = self.parameter_specs()[parameter - 1]
        return (getattr(self, attribute) - minimum) / (maximum - minimum)

    def set_parameter_ratio(self, parameter: int, ratio: float):
        attribute, minimum, maximum, step = self.parameter_specs()[parameter - 1]
        ratio = max(0.0, min(1.0, float(ratio)))
        steps = round((maximum - minimum) / step)
        value = minimum + round(ratio * steps) * step
        setattr(self, attribute, int(value) if isinstance(minimum, int) else round(value, 2))

    def adjust(self, parameter: int, direction: int):
        if parameter not in (1, 2) or direction not in (-1, 1):
            raise ValueError("parâmetro ou direção inválidos")
        specs = self.parameter_specs()
        if parameter > len(specs):
            return
        attribute, minimum, maximum, step = specs[parameter - 1]
        value = max(minimum, min(maximum, getattr(self, attribute) + step * direction))
        setattr(self, attribute, int(value) if isinstance(minimum, int) else round(value, 2))

    def parameter_labels(self):
        if self.focus == "base":
            if self.mode == "baixa_luz":
                return (f"gama: {self.gamma:.2f}", f"CLAHE clip: {self.clahe_clip:.1f}")
            if self.mode == "contraste":
                return (f"CLAHE clip: {self.contrast_clip:.1f}", f"tiles: {self.clahe_tiles}x{self.clahe_tiles}")
            if self.mode == "marcadores":
                return (f"sensibilidade: {self.marker_threshold}",
                        f"fragmento mínimo: {self.marker_min_area} px")
        else:
            if self.noise_mode == "sal_pimenta":
                return (f"mediana: {self.median_kernel}x{self.median_kernel}", f"limiar: {self.impulse_threshold}")
            if self.noise_mode == "listras":
                return (f"raio notch: {self.notch_radius}", f"pares de picos: {self.notch_pairs}")
            if self.noise_mode == "estatico":
                return (f"forca NLM: {self.static_strength}", f"busca: {self.static_search}x{self.static_search}")
        return ("sem parametros", "")


def _clahe(channel, clip, tiles):
    return cv2.createCLAHE(clipLimit=clip, tileGridSize=(tiles, tiles)).apply(channel)


def remove_impulse_noise(frame, kernel=5, threshold=35):
    """Mediana integral em ruído denso; substituição seletiva em pontos raros."""
    median = cv2.medianBlur(frame, kernel)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray_median = cv2.cvtColor(median, cv2.COLOR_BGR2GRAY)
    difference = np.abs(gray.astype(np.int16) - gray_median.astype(np.int16))
    # Na gravação, muitos impulsos foram espalhados pela compressão do vídeo.
    # A máscara seletiva deixa seus halos; a mediana integral remove o conjunto.
    if np.mean(difference > threshold) > 0.03:
        return median
    result = frame.copy()
    mask = difference > threshold
    result[mask] = median[mask]
    return result


def remove_periodic_noise(frame, radius=4, pairs=3):
    """Acha picos espectrais isolados e aplica notches simétricos na FFT."""
    height, width = frame.shape[:2]
    if min(height, width) < 32:
        return frame.copy()

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
    window = np.outer(np.hanning(height), np.hanning(width)).astype(np.float32)
    spectrum = np.fft.fftshift(np.fft.fft2((gray - gray.mean()) * window))
    log_magnitude = np.log1p(np.abs(spectrum)).astype(np.float32)
    score = log_magnitude - cv2.GaussianBlur(log_magnitude, (0, 0), 8)

    cy, cx = height // 2, width // 2
    yy, xx = np.ogrid[:height, :width]
    dc_radius = max(8, round(min(height, width) * 0.05))
    central = (yy - cy) ** 2 + (xx - cx) ** 2 < dc_radius ** 2
    score[central] = -np.inf
    mask = np.ones((height, width), np.float32)

    for _ in range(pairs):
        py, px = np.unravel_index(np.argmax(score), score.shape)
        if score[py, px] < 2.0:
            break  # sem pico isolado: preservar a cena
        conjugate = ((2 * cy - py) % height, (2 * cx - px) % width)
        for qy, qx in ((py, px), conjugate):
            distance2 = (yy - qy) ** 2 + (xx - qx) ** 2
            mask *= 1 - np.exp(-distance2 / (2 * radius ** 2))
            margin = max(8, 2 * radius)
            score[max(0, qy - margin):min(height, qy + margin + 1),
                  max(0, qx - margin):min(width, qx + margin + 1)] = -np.inf

    mask[central] = 1.0  # mantém o brilho médio e as estruturas grandes
    spectrum_color = np.fft.fftshift(
        np.fft.fft2(frame.astype(np.float32), axes=(0, 1)), axes=(0, 1)
    )
    recovered = np.fft.ifft2(
        np.fft.ifftshift(spectrum_color * mask[..., None], axes=(0, 1)), axes=(0, 1)
    )
    return np.clip(np.real(recovered), 0, 255).astype(np.uint8)


def remove_static_noise(frame, strength=10, search=7):
    # Estática colorida: NLM só na luminância + mediana/gaussiano na crominância (apenas o frame atual).
    y = cv2.cvtColor(frame, cv2.COLOR_BGR2YCrCb)[:, :, 0].astype(np.float32)
    smooth = cv2.GaussianBlur(y, (0, 0), 2)
    gradient = np.hypot(cv2.Sobel(smooth, cv2.CV_32F, 1, 0), cv2.Sobel(smooth, cv2.CV_32F, 0, 1))
    flat = gradient <= np.percentile(gradient, 50)
    residual = (y - smooth)[flat]
    sigma = 1.4826 * np.median(np.abs(residual - np.median(residual)))
    if sigma <= 2.0:
        return frame.copy()                        # sem estática: preserva a cena
    lum, cr, cb = cv2.split(cv2.cvtColor(frame, cv2.COLOR_BGR2YCrCb))
    search = int(search) | 1                       # janela de busca precisa ser ímpar
    lum = cv2.fastNlMeansDenoising(lum, None, float(strength), 5, search)
    cr = cv2.GaussianBlur(cv2.medianBlur(cr, 5), (0, 0), 3)
    cb = cv2.GaussianBlur(cv2.medianBlur(cb, 5), (0, 0), 3)
    return cv2.cvtColor(cv2.merge((lum, cr, cb)), cv2.COLOR_YCrCb2BGR)


# ---------------------------------------------------------------------------
# Segmentação dos marcadores (pilotos) inteiros, da tampa à base.
# Estratégia "das pontas para o corpo": corpo branco sobre parede branca não se
# separa por limiar; as pontas (tampas azuis / bases pretas) sim. Achamos as
# pontas, testamos se há um corpo contínuo entre cada par e montamos a máscara
# de cada marcador com cápsula + watershed (resolve a sobreposição).
# ---------------------------------------------------------------------------

_MARKER_COLORS = ((0, 0, 255), (0, 200, 0), (255, 0, 0), (0, 200, 255),
                  (255, 0, 255), (255, 255, 0), (128, 0, 255), (0, 128, 255))
_PROFILE_HALF = 24          # meia-largura (px) da grade perpendicular ao eixo
_PROFILE_SHIFT = 8          # deslocamento lateral máximo do eixo testado
_BODY_PERCENTILE = 30       # o corpo precisa aparecer em >= 70% do comprimento
_BODY_MIN_SCORE = 0.5       # evidência mínima de corpo para aceitar um par
_PAIR_DIST = (30, 140)      # distância plausível entre tampa e base (px, 320x240)


def _gray_world(frame):
    """Remove a dominante de cor do flash (média de cada canal = média geral)."""
    f = frame.astype(np.float32)
    means = f.reshape(-1, 3).mean(0)
    return np.clip(f * (means.mean() / (means + 1e-6)), 0, 255).astype(np.uint8)


def _wall_mask(frame, l_min=90):
    """Paredes = tudo que não é teto/papelão (bege: b* alto e claro)."""
    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
    b_star = cv2.GaussianBlur(lab[:, :, 2], (0, 0), 3)
    threshold, _ = cv2.threshold(b_star, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    beige = ((b_star >= threshold) & (lab[:, :, 0] > l_min)).astype(np.uint8)
    beige = cv2.morphologyEx(beige, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(beige)
    big = [k for k in range(1, count) if stats[k, cv2.CC_STAT_AREA] > 0.02 * beige.size]
    beige = np.isin(labels, big).astype(np.uint8)
    beige = cv2.dilate(beige, np.ones((7, 7), np.uint8))
    return beige == 0


def _detect_marker_ends(frame, region, threshold=25, min_area=18):
    """Tampas e bases: black-hat (escuros pequenos) + limiar absoluto (pretos grandes)."""
    lum = cv2.bilateralFilter(cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)[:, :, 0], 7, 20, 5)
    blackhat = cv2.morphologyEx(lum, cv2.MORPH_BLACKHAT,
                                cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21)))
    reference = np.median(lum[region]) if region.any() else np.median(lum)
    mask = (((blackhat > threshold) | (lum < 0.45 * reference)) & region).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
    hsv = cv2.cvtColor(_gray_world(frame), cv2.COLOR_BGR2HSV)

    ends = []
    for k in range(1, count):
        if stats[k, cv2.CC_STAT_AREA] < min_area:
            continue
        ys, xs = np.nonzero(labels == k)
        if len(xs) < 3:
            continue
        eigen = np.linalg.eigvalsh(np.cov(np.vstack([xs, ys])))
        minor, major = 4 * np.sqrt(max(eigen[0], 0)), 4 * np.sqrt(max(eigen[1], 0))
        if major > 25 and minor < 5:
            continue  # traço longo e fino: dobra ou quina do papelão
        pixels = hsv[labels == k]
        blue = 95 <= np.median(pixels[:, 0]) <= 135 and np.percentile(pixels[:, 1], 75) > 78
        ends.append({"c": centroids[k].astype(float), "area": int(stats[k, cv2.CC_STAT_AREA]),
                     "wd": float(minor), "lab": k, "blue": bool(blue), "cap": 1})

    typical = [e["area"] for e in ends if e["area"] >= 60]
    typical = np.median(typical) if typical else 100.0
    for end in ends:  # mancha bem maior que uma tampa = duas bases fundidas (sobreposição)
        end["cap"] = 2 if end["area"] > 1.6 * typical else 1
    return ends, labels


def _profile_grid(lum, a, b, half=_PROFILE_HALF, t0=0.15, t1=0.85):
    """Amostra a imagem numa grade alinhada a a->b (linhas: ao longo; colunas: através)."""
    v = b - a
    length = np.linalg.norm(v)
    u = v / length
    n = np.array([-u[1], u[0]])
    ts = np.linspace(t0, t1, max(int(length * (t1 - t0)), 5))
    offsets = np.arange(-half, half + 1)
    points = (a[None, None, :] + ts[:, None, None] * v[None, None, :]
              + offsets[None, :, None] * n[None, None, :])
    return cv2.remap(lum, points[..., 0].astype(np.float32), points[..., 1].astype(np.float32),
                     cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def _body_score(lum, a, b, width_ref):
    """Evidência de corpo entre duas pontas (vetorizado para rodar em tempo real).

    Para cada deslocamento c e largura wd, a faixa central deve ser mais clara que
    as duas laterais, mais escura que as duas (sombra) ou limitada por dois
    contornos escuros; o percentil 30 ao longo do eixo exige continuidade.
    """
    grid = _profile_grid(lum, a, b)
    rows, cols = grid.shape
    cumsum = np.concatenate([np.zeros((rows, 1), np.float32), np.cumsum(grid, axis=1)], axis=1)
    pair_min = np.minimum(grid[:, :-1], grid[:, 1:])      # mínimo de 2 colunas vizinhas

    combos = []
    for wd in range(max(4, int(0.6 * width_ref)), int(1.3 * width_ref) + 2):
        for c in range(-_PROFILE_SHIFT, _PROFILE_SHIFT + 1):
            left = _PROFILE_HALF + c - wd // 2
            right = left + wd
            if left - 4 >= 0 and right + 5 <= cols:
                combos.append((c, wd, left, right))
    if not combos:
        return -1e9, 0
    shift = np.array([x[0] for x in combos])
    left = np.array([x[2] for x in combos])
    right = np.array([x[3] for x in combos])

    inner = (cumsum[:, right] - cumsum[:, left + 1]) / (right - left - 1)
    flank_left = (cumsum[:, left + 1] - cumsum[:, left - 4]) / 5.0
    flank_right = (cumsum[:, right + 5] - cumsum[:, right]) / 5.0
    bright = np.minimum(inner - flank_left, inner - flank_right)
    dark = np.minimum(flank_left - inner, flank_right - inner)
    outline = inner - np.maximum(pair_min[:, left - 1], pair_min[:, right])

    scores = np.max(np.percentile(np.stack([bright, dark, outline]), _BODY_PERCENTILE, axis=1), axis=0)
    best = int(np.argmax(scores))
    return float(scores[best]), int(shift[best])


def _segment_distance(p, a, b):
    v = b - a
    t = np.clip(np.dot(p - a, v) / max(np.dot(v, v), 1e-6), 0, 1)
    return float(np.linalg.norm(p - (a + t * v)))


def _pair_marker_ends(lum, ends, labels):
    """Escolhe quais pontas formam o mesmo marcador."""
    labels_dilated = cv2.dilate(labels.astype(np.float32), np.ones((7, 7), np.uint8)).astype(np.int32)
    large = {e["lab"] for e in ends if e["area"] >= 60}
    candidates = []
    for i in range(len(ends)):
        for j in range(i + 1, len(ends)):
            a, b = ends[i]["c"], ends[j]["c"]
            distance = float(np.linalg.norm(a - b))
            if not _PAIR_DIST[0] <= distance <= _PAIR_DIST[1]:
                continue
            # o eixo não pode passar por cima da tampa de OUTRO marcador
            ts = np.linspace(0.12, 0.88, 60)
            pts = np.round(a[None] + ts[:, None] * (b - a)[None]).astype(int)
            pts[:, 0] = np.clip(pts[:, 0], 0, labels.shape[1] - 1)
            pts[:, 1] = np.clip(pts[:, 1], 0, labels.shape[0] - 1)
            crossed = set(labels_dilated[pts[:, 1], pts[:, 0]].tolist()) - {0, ends[i]["lab"], ends[j]["lab"]}
            if crossed & large:
                continue
            width_ref = max([ends[k]["wd"] for k in (i, j) if ends[k]["cap"] == 1] + [8.0])
            score, shift = _body_score(lum, a, b, width_ref)
            if score >= _BODY_MIN_SCORE:
                candidates.append({"i": i, "j": j, "sc": score, "c": shift, "d": distance, "we": width_ref})

    # absorção: um par que é trecho de outro mais longo e colinear (logotipo) sai
    def is_sub(p):
        pa, pb = ends[p["i"]]["c"], ends[p["j"]]["c"]
        for q in candidates:
            if q["d"] > p["d"] + 10 and q["sc"] >= 0.4 * p["sc"]:
                qa, qb = ends[q["i"]]["c"], ends[q["j"]]["c"]
                if _segment_distance(pa, qa, qb) < 6 and _segment_distance(pb, qa, qb) < 6:
                    return True
        return False
    candidates = [p for p in candidates if not is_sub(p)]
    candidates.sort(key=lambda p: -p["sc"] * min(1.0, p["d"] / 60.0))

    used = [0] * len(ends)
    internal = [False] * len(ends)
    pairs = []
    for p in candidates:
        i, j = p["i"], p["j"]
        if internal[i] or internal[j] or used[i] >= ends[i]["cap"] or used[j] >= ends[j]["cap"]:
            continue
        used[i] += 1
        used[j] += 1
        pairs.append(p)
        a, b = ends[i]["c"], ends[j]["c"]
        v = b - a
        length = np.linalg.norm(v)
        u = v / length
        n = np.array([-u[1], u[0]])
        radius = max(6.0, 0.9 * min(p["we"], 16) / 2 + 2)
        for k, end in enumerate(ends):  # marcas dentro do corpo aceito deixam de ser pontas
            if k not in (i, j):
                t = np.dot(end["c"] - a, u)
                s = np.dot(end["c"] - a, n) - p["c"]
                if 4 < t < length - 4 and abs(s) < radius:
                    internal[k] = True

    singles = [k for k in range(len(ends)) if used[k] == 0 and not internal[k]
               and (ends[k]["blue"] or ends[k]["area"] >= 100)]
    return pairs, singles


def _marker_width(lum, a, b, shift, wmin=8, wmax=22):
    """Largura pela distância entre os dois vales (contornos) do perfil médio."""
    mean_profile = _profile_grid(lum, a, b).mean(0)
    center = _PROFILE_HALF + shift
    lo = max(center - wmax // 2 - 1, 0)
    left = mean_profile[lo:center - wmin // 2 + 1]
    right = mean_profile[center + wmin // 2:center + wmax // 2 + 2]
    if len(left) == 0 or len(right) == 0:
        return float(wmin)
    width = (center + wmin // 2 + int(np.argmin(right))) - (lo + int(np.argmin(left)))
    return float(np.clip(width, wmin, wmax))


def _build_marker_labels(frame, lum, ends, labels, pairs, singles):
    """Cápsula ao longo do eixo + watershed com marcadores -> rótulo por marcador."""
    height, width = frame.shape[:2]
    yy, xx = np.mgrid[:height, :width]
    capsules, axes = [], []
    for p in pairs:
        a, b = ends[p["i"]]["c"], ends[p["j"]]["c"]
        u = (b - a) / np.linalg.norm(b - a)
        n = np.array([-u[1], u[0]])
        cap_widths = [0.9 * ends[k]["wd"] for k in (p["i"], p["j"])
                      if ends[k]["cap"] == 1 and ends[k]["area"] >= 60]
        w = float(np.clip(max(cap_widths), 8, 16)) if cap_widths else _marker_width(lum, a, b, p["c"])
        origin = a + float(np.clip(p["c"], -0.35 * w, 0.35 * w)) * n
        t = (xx - origin[0]) * u[0] + (yy - origin[1]) * u[1]
        s = (xx - origin[0]) * n[0] + (yy - origin[1]) * n[1]
        extents = []
        for k in (p["i"], p["j"]):  # vai até onde chegam os pixels das duas pontas
            blob = (labels == ends[k]["lab"]) & (np.abs(s) <= w / 2 + 1)
            extents.append(t[blob] if blob.any() else np.array([np.dot(ends[k]["c"] - origin, u)]))
        t0 = min(extents[0].min(), extents[1].min())
        t1 = max(extents[0].max(), extents[1].max())
        capsules.append((np.abs(s) <= w / 2 + 1.5) & (t >= t0) & (t <= t1))
        axes.append((origin + (t0 + 2) * u, origin + (t1 - 2) * u))
    for k in singles:  # só uma ponta visível: marcador parcialmente oculto
        capsules.append(labels == ends[k]["lab"])
        axes.append(None)

    result = np.zeros((height, width), np.int32)
    if not capsules:
        return result, 0
    seeds = np.zeros((height, width), np.int32)
    union = np.zeros((height, width), np.uint8)
    for capsule in capsules:
        union |= capsule.astype(np.uint8)
    seeds[cv2.dilate(union, np.ones((5, 5), np.uint8)) == 0] = 1
    for index, (capsule, axis) in enumerate(zip(capsules, axes)):
        if axis is None:
            seeds[capsule] = index + 2
        else:
            line = np.zeros((height, width), np.uint8)
            cv2.line(line, tuple(int(round(v)) for v in axis[0]), tuple(int(round(v)) for v in axis[1]), 1, 1)
            seeds[line > 0] = index + 2
    watershed = cv2.watershed(cv2.GaussianBlur(frame, (0, 0), 0.8), seeds.copy())
    for index, capsule in enumerate(capsules):
        mask = ((watershed == index + 2) & capsule).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8)) > 0
        result[mask & (result == 0)] = index + 1
    return result, len(pairs)


def segment_marker_edges(frame, threshold=25, min_area=14,
                         roi=(0.17, 0.35, 0.92, 0.89)):
    """Máscara colorida dos marcadores inteiros (tampa à base) na ROI.

    Mantém nome, parâmetros e retorno (BGR) da versão anterior:
    - threshold: sensibilidade do black-hat que detecta as pontas;
    - min_area: área mínima (px) de cada ponta;
    - roi: retângulo normalizado onde as pontas são procuradas.
    Cada marcador recebe uma cor; pontas isoladas (marcador parcialmente oculto)
    aparecem em cinza. Fundo preto.
    """
    height, width = frame.shape[:2]
    x0, y0, x1, y1 = (int(roi[0] * width), int(roi[1] * height),
                      int(roi[2] * width), int(roi[3] * height))
    x0, x1 = sorted((max(0, min(width, x0)), max(0, min(width, x1))))
    y0, y1 = sorted((max(0, min(height, y0)), max(0, min(height, y1))))
    if x1 - x0 < 5 or y1 - y0 < 5:
        return np.zeros_like(frame)

    region = np.zeros((height, width), bool)
    region[y0:y1, x0:x1] = True
    region &= _wall_mask(frame)

    ends, labels = _detect_marker_ends(frame, region, threshold, min_area)
    lum = cv2.bilateralFilter(cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)[:, :, 0], 5, 15, 3).astype(np.float32)
    pairs, singles = _pair_marker_ends(lum, ends, labels)
    marker_labels, complete = _build_marker_labels(frame, lum, ends, labels, pairs, singles)

    output = np.zeros_like(frame)
    for index in range(1, marker_labels.max() + 1):
        color = _MARKER_COLORS[(index - 1) % len(_MARKER_COLORS)] if index <= complete else (140, 140, 140)
        output[marker_labels == index] = color
    cv2.rectangle(output, (x0, y0), (x1 - 1, y1 - 1), (60, 60, 60), 1)
    return output


def process_frame(frame_bgr, settings=None):
    """Recebe BGR e devolve BGR: ruído -> realce -> espelhamento opcional."""
    if frame_bgr is None:
        return None
    if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3 or frame_bgr.dtype != np.uint8:
        raise ValueError("process_frame espera uma imagem BGR uint8 de 3 canais")

    settings = settings or ProcessingSettings()
    if settings.mode not in BASE_MODES or settings.noise_mode not in NOISE_MODES:
        raise ValueError("modo de PDI inválido")

    if settings.noise_mode == "sal_pimenta":
        result = remove_impulse_noise(frame_bgr, settings.median_kernel, settings.impulse_threshold)
    elif settings.noise_mode == "listras":
        result = remove_periodic_noise(frame_bgr, settings.notch_radius, settings.notch_pairs)
    elif settings.noise_mode == "estatico":
        result = remove_static_noise(frame_bgr, settings.static_strength, settings.static_search)
    else:
        result = frame_bgr.copy()

    if settings.mode == "baixa_luz":
        y, cr, cb = cv2.split(cv2.cvtColor(result, cv2.COLOR_BGR2YCrCb))
        y = cv2.bilateralFilter(y, 5, 20, 5)
        lut = np.clip(255 * (np.arange(256) / 255) ** settings.gamma, 0, 255).astype(np.uint8)
        y = _clahe(cv2.LUT(y, lut), settings.clahe_clip, settings.clahe_tiles)
        result = cv2.cvtColor(cv2.merge((y, cr, cb)), cv2.COLOR_YCrCb2BGR)
    elif settings.mode == "contraste":
        lab = cv2.cvtColor(result, cv2.COLOR_BGR2LAB)
        lab[:, :, 0] = _clahe(lab[:, :, 0], settings.contrast_clip, settings.clahe_tiles)
        result = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
    elif settings.mode == "marcadores":
        result = segment_marker_edges(result, settings.marker_threshold,
                                      settings.marker_min_area, settings.marker_roi)

    return cv2.flip(result, 1) if settings.mirror else result
