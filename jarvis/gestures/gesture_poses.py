"""Gestos (lógica pura): pontos da mão, poses e o classificador, ajustes (Tuning), qualidade dos quadros e os filtros (One Euro)."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path

import numpy as np

from jarvis.core.data_dir import data_file

WRIST = 0

THUMB = (1, 2, 3, 4)

FINGERS = {
    "index": (5, 6, 7, 8),
    "middle": (9, 10, 11, 12),
    "ring": (13, 14, 15, 16),
    "pinky": (17, 18, 19, 20),
}

INDEX_MCP = 5

MIDDLE_MCP = 9

PALM_POINTS = (0, 5, 9, 13, 17)

DIRECTIONS = ("up", "down", "left", "right")

CALIBRATION_FILE = data_file("gestos_calibracao.json")

CALIBRATION_VERSION = 1

logger = logging.getLogger("jarvis-gestures")


class Pose(str, Enum):
    NONE = "none"  # transição ou pose ambígua
    OPEN = "open"
    FIST = "fist"
    POINT = "point"
    TWO = "two"
    PINCH = "pinch"
    THUMB_DOWN = "thumb_down"
    THUMB_UP = "thumb_up"
    THREE = "three"  # indicador, médio e anelar (com a janela pega: tela 3)
    ROCK = "rock"  # 🤘 indicador e mindinho


class State(str, Enum):
    IDLE = "idle"  # desarmado: só a mão aberta parada faz algo (arma)
    ARMED = "armed"
    GRAB = "grab"  # punho fechado segurando a janela em foco
    CLOSE = "close"  # polegar para baixo: contagem para fechar
    MOUSE = "mouse"  # mouse no ar


@dataclass(frozen=True)
class Hand:
    """One detected hand: MediaPipe landmarks of a mirrored frame."""

    points: np.ndarray  # (21, 3) x, y normalizados no quadro; z na escala de x
    world: np.ndarray | None = None  # (21, 3) em metros, quando o detector fornece
    aspect: float = 16 / 9  # largura / altura do quadro
    handedness: str = ""
    score: float = 1.0


@dataclass(frozen=True)
class Shape:
    pose: Pose
    extended: dict[str, bool]
    folded: dict[str, bool]
    pinch: float  # distância polegar–indicador / tamanho da palma
    palm: float  # tamanho da palma (pulso → base do dedo médio) em alturas de quadro
    center: tuple[float, float]  # centro da palma em alturas de quadro (x * proporção)
    pointer: tuple[float, float]  # base do indicador, normalizada de 0 a 1 (mouse no ar)
    metrics: dict[str, float] = field(default_factory=dict)  # ângulos e razões usados (calibração)


@dataclass(frozen=True)
class Tuning:
    """Limiares do reconhecimento. Tempos em segundos, distâncias em alturas de quadro."""

    stable_pose_s: float = 0.12  # uma pose só vale depois de durar isso
    still_speed: float = 0.35  # abaixo disso (alturas/s) a mão está "parada"
    arm_hold_s: float = 1.0
    idle_disarm_s: float = 12.0
    lost_disarm_s: float = 5.0
    lost_grace_s: float = 0.3  # quadros sem mão tolerados antes de cancelar um gesto
    cooldown_s: float = 0.8
    window_cooldown_s: float = 1.2  # depois de soltar uma janela a mão relaxa e fecha sozinha
    grab_confirm_s: float = 0.3  # punho segurado antes de pegar a janela
    grab_cancel_s: float = 4.0  # punho parado por tanto tempo sem direção cancela
    release_none_s: float = 0.4  # pose ambígua por tanto tempo enquanto segura = soltou
    throw_distance: float = 0.12  # mínimo; com a mão perto da câmera vale throw_palms palmas
    throw_palms: float = 0.6
    maximize_max_move: float = 0.07
    maximize_palms: float = 0.35
    close_hold_s: float = 1.2
    panel_hold_s: float = 1.0  # dois dedos parados por tanto tempo mostram/escondem o painel de gestos
    swipe_distance: float = 0.16
    swipe_max_s: float = 0.5
    swipe_min_speed: float = 0.55  # no teste real o swipe de aba saiu a ~0,8/s
    swipe_settle_s: float = 0.45  # o swipe para baixo só vale se a mão parar ainda no quadro
    tab_cooldown_s: float = 0.35
    return_block_s: float = 0.8  # ignora o movimento de volta depois de um swipe de aba
    wipe_window_s: float = 2.0
    wipe_amplitude: float = 0.07
    wipe_segments: int = 3
    mouse_enter_s: float = 0.9
    mouse_exit_s: float = 1.0
    mouse_lost_s: float = 8.0
    pinch_on: float = 0.3
    pinch_off: float = 0.45
    closing_pinch: float = 0.38  # polegar chegando no indicador: segura o cursor para o clique não escorregar
    drag_after_s: float = 0.35
    click_freeze_s: float = 0.12
    mouse_box: tuple[float, float, float, float] = (0.2, 0.15, 0.8, 0.7)  # região do quadro → todas as telas
    mouse_epsilon: float = 0.0004
    point_still_s: float = 0.2  # indicador parado por isso marca o ponto apontado
    point_voice_tail_s: float = 2.0  # depois de uma fala, apontar ainda não liga o mouse no ar

    # Poses (classify). Ângulos em graus; "reach" e distâncias do polegar em tamanhos de palma.
    # São os valores que a calibração (python gestures.py --calibrate) ajusta para a sua mão.
    extend_bend: float = 70.0  # dedo esticado: curva menor que isso...
    extend_reach: float = 1.12  # ...e ponta longe do pulso (ponta→pulso / junta do meio→pulso)
    fold_bend: float = 80.0  # dedo dobrado: curva maior que isso ou ponta perto do pulso
    fold_reach: float = 1.0
    open_bend: float = 30.0  # dedo "claramente aberto": impede o polegar para baixo
    open_reach: float = 1.25
    thumb_extend_bend: float = 40.0
    thumb_extend_out: float = 0.6
    thumb_fold_out: float = 0.45
    pinch_pose: float = 0.3  # polegar–indicador abaixo disso é pinça
    thumb_down_min: float = 0.25  # componente vertical do polegar (1 = apontando reto para baixo)
    thumb_down_curl: float = 42.0  # curva média mínima dos dedos no polegar para baixo
    reference_palm: float = 0.18  # palma na distância de uso (alturas de quadro); escala swipes e "parada"

    # Histerese das poses: entrar pede N quadros seguidos (e stable_pose_s); sair, menos.
    pose_enter_frames: int = 4
    pose_exit_frames: int = 3

    # Qualidade: quadros piores que isso valem como "sem mão" (a tolerância lost_grace_s cobre os curtos).
    min_score: float = 0.5  # confiança do MediaPipe (handedness)
    min_inside: float = 0.8  # fração dos 21 pontos dentro do quadro (mão saindo pela borda)
    max_palm_jump: float = 0.35  # a palma não muda tanto de tamanho em um quadro: é erro do detector

    # Suavização One Euro. Velocidades em palmas/s (relativas a reference_palm), então o filtro
    # se comporta igual com a mão perto ou longe da câmera.
    landmark_min_cutoff: float = 3.0
    landmark_beta: float = 0.6
    center_min_cutoff: float = 1.5
    center_beta: float = 0.5
    pointer_min_cutoff: float = 0.8
    pointer_beta: float = 4.0

    @classmethod
    def load(cls, path: Path | str | None = None, base: Tuning | None = None) -> Tuning:
        """Tuning with the personal thresholds of gestos_calibracao.json, when the file exists.

        Only the calibrated fields are read; a broken or foreign file is ignored with a warning.
        """
        base = base or cls()
        path = Path(path) if path is not None else CALIBRATION_FILE
        if not path.exists():
            return base
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            values = data.get("tuning", {}) if isinstance(data, dict) else {}
            if not isinstance(values, dict):
                raise ValueError("campo 'tuning' inválido")
            changes: dict[str, float] = {}
            for name in CALIBRATED_FIELDS:
                value = values.get(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                    changes[name] = float(value)
            logger.info("Gestos: calibração pessoal carregada de %s (%d limiares).", path.name, len(changes))
            return replace(base, **changes)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Gestos: ignorei %s (%s); usando os limiares padrão.", path.name, exc)
            return base


# Limiares que a calibração mede e grava (o resto do Tuning é comportamento, não a sua mão).
CALIBRATED_FIELDS = (
    "extend_bend",
    "extend_reach",
    "fold_bend",
    "fold_reach",
    "thumb_extend_bend",
    "thumb_extend_out",
    "thumb_fold_out",
    "pinch_pose",
    "pinch_on",
    "pinch_off",
    "closing_pinch",
    "thumb_down_min",
    "thumb_down_curl",
    "reference_palm",
)


@dataclass(frozen=True)
class Command:
    kind: str
    direction: str | None = None
    vector: tuple[float, float] = (0.0, 0.0)
    point: tuple[float, float] | None = None
    step: int = 0
    name: str | None = None  # gesto personalizável ("ok", "rock"...), para kind == "gesture"


@dataclass(frozen=True)
class Status:
    state: State
    pose: Pose
    hand: bool
    charging: str | None = None  # "arm" | "mouse_on" | "mouse_off" | "close" | "panel"
    progress: float | None = None
    direction: str | None = None
    dragging: bool = False
    gesture: str | None = None  # gesto carregando quando charging == "gesture"
    screen: int | None = None  # tela escolhida com os dedos quando charging == "screen"


@dataclass(frozen=True)
class CustomTuning:
    """Limiares dos gestos personalizáveis (separados do Tuning, que é da calibração)."""

    hold_s: float = 0.7  # rock e joinha parados
    ok_hold_s: float = 0.8
    dial_arm_s: float = 0.2  # pinça segurada antes de o volume começar a contar
    volume_step: float = 0.06  # subida/descida da pinça por degrau de volume (alturas de quadro)
    volume_step_palms: float = 0.35  # ...ou isso em palmas, com a mão perto da câmera
    screen_pick_s: float = 0.5  # janela pega + dedos parados
    cover_hold_s: float = 1.0
    cover_recent_s: float = 1.5  # a mão tem de ter aparecido pouco antes de tapar
    pair_window_s: float = 0.9
    pair_change: float = 0.22  # afastar/aproximar as mãos pelo menos isso (alturas de quadro)
    pair_ratio: float = 1.4


# Janela da velocidade da mão: o começo de um movimento só aparece depois dela.
SPEED_WINDOW_S = 0.15

# Pontos recentes do indicador, para escolher o ponto apontado de antes de a mão começar a baixar.
POINT_TRAIL_S = 0.5

FINGER_COUNT = {Pose.POINT: 1, Pose.TWO: 2, Pose.THREE: 3}

HOLD_GESTURES = {Pose.THUMB_UP: "joinha", Pose.ROCK: "rock"}


DEFAULT_TUNING = Tuning()


# ───────────────────────── poses ─────────────────────────


def _angle(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na < 1e-9 or nb < 1e-9:
        return 0.0
    cos = float(np.dot(a, b)) / (na * nb)
    return math.degrees(math.acos(max(-1.0, min(1.0, cos))))


def _shape_points(hand: Hand) -> np.ndarray:
    if hand.world is not None:
        return np.asarray(hand.world, dtype=float)
    points = np.asarray(hand.points, dtype=float).copy()
    points[:, 0] *= hand.aspect
    points[:, 2] *= hand.aspect
    return points


def palm_size(hand: Hand) -> float:
    """Wrist → middle-finger base in frame heights (how big the hand looks)."""
    flat = np.asarray(hand.points, dtype=float)[:, :2] * (hand.aspect, 1.0)
    return max(float(np.linalg.norm(flat[MIDDLE_MCP] - flat[WRIST])), 1e-6)


def anchors(hand: Hand) -> tuple[tuple[float, float], tuple[float, float]]:
    """Palm center (frame heights, x * aspect) and index base (0..1) of a hand."""
    points = np.asarray(hand.points, dtype=float)
    center = points[list(PALM_POINTS), :2].mean(axis=0) * (hand.aspect, 1.0)
    pointer = points[INDEX_MCP, :2]
    return (float(center[0]), float(center[1])), (float(pointer[0]), float(pointer[1]))


def classify(hand: Hand, tuning: Tuning | None = None) -> Shape:
    """Pose of one hand, using joint angles and palm-relative distances (tilted, near or far)."""
    tuning = tuning or DEFAULT_TUNING
    s = _shape_points(hand)
    flat = np.asarray(hand.points, dtype=float)[:, :2] * (hand.aspect, 1.0)
    palm3d = max(float(np.linalg.norm(s[MIDDLE_MCP] - s[WRIST])), 1e-6)
    palm = palm_size(hand)

    extended: dict[str, bool] = {}
    folded: dict[str, bool] = {}
    metrics: dict[str, float] = {}
    for name, (mcp, pip, dip, tip) in FINGERS.items():
        bend = _angle(s[pip] - s[mcp], s[tip] - s[dip])
        reach = float(np.linalg.norm(s[tip] - s[WRIST])) / max(float(np.linalg.norm(s[pip] - s[WRIST])), 1e-6)
        # Calibrado com a mão real: palma aberta tem dedos com até ~65° de curva; num punho
        # frouxo o mindinho fica em ~60–75° com a ponta quase na altura da junta do meio.
        extended[name] = bend < tuning.extend_bend and reach > tuning.extend_reach
        folded[name] = bend > tuning.fold_bend or reach < tuning.fold_reach
        metrics[f"{name}_bend"], metrics[f"{name}_reach"] = bend, reach

    cmc, mcp, ip, tip = THUMB
    thumb_bend = _angle(s[ip] - s[mcp], s[tip] - s[ip])
    thumb_out = float(np.linalg.norm(s[tip] - s[INDEX_MCP])) / palm3d
    extended["thumb"] = thumb_bend < tuning.thumb_extend_bend and thumb_out > tuning.thumb_extend_out
    folded["thumb"] = thumb_out < tuning.thumb_fold_out
    pinch = float(np.linalg.norm(s[tip] - s[FINGERS["index"][3]])) / palm3d
    thumb_dir = flat[tip] - flat[mcp]
    thumb_down = float(thumb_dir[1] / max(float(np.linalg.norm(thumb_dir)), 1e-6))
    if hand.world is not None:  # em 3D o polegar apontado para baixo e para a câmera aparece melhor
        world = np.asarray(hand.world, dtype=float)
        vector = world[tip] - world[mcp]
        thumb_down = max(thumb_down, float(vector[1] / max(float(np.linalg.norm(vector)), 1e-6)))
    four = ("index", "middle", "ring", "pinky")
    curl = sum(metrics[f"{f}_bend"] for f in four) / 4
    clearly_open = any(
        metrics[f"{f}_bend"] < tuning.open_bend and metrics[f"{f}_reach"] > tuning.open_reach for f in four
    )
    metrics.update(
        thumb_bend=thumb_bend,
        thumb_out=thumb_out,
        thumb_dir_y=float(thumb_dir[1] / max(float(np.linalg.norm(thumb_dir)), 1e-6)),
        thumb_down=thumb_down,
        curl=curl,
        pinch=pinch,
        palm=palm,
    )

    pose = Pose.NONE
    if extended["thumb"] and thumb_down >= tuning.thumb_down_min and curl >= tuning.thumb_down_curl and not clearly_open:
        # Polegar para baixo como sai de verdade na webcam: dedos semidobrados (~50°, vistos de
        # lado) e o polegar esticado, uns 20° abaixo da horizontal. Segurar 1,2 s fecha a janela.
        pose = Pose.THUMB_DOWN
    # Punho: nenhum dedo esticado e pelo menos três dobrados. Vem antes da pinça porque, no punho,
    # o polegar por cima do indicador encosta na ponta dele.
    elif not any(extended[f] for f in four) and sum(folded[f] for f in four) >= 3:
        pose = Pose.FIST
        if extended["thumb"]:
            others = [i for i in range(21) if i not in (ip, tip)]
            if metrics["thumb_dir_y"] < -0.7 and flat[tip][1] < flat[others, 1].min() - 0.1 * palm:
                pose = Pose.THUMB_UP
    elif pinch < tuning.pinch_pose:
        pose = Pose.PINCH
    elif all(extended[f] for f in four):
        pose = Pose.OPEN
    elif extended["index"] and all(folded[f] for f in ("middle", "ring", "pinky")):
        pose = Pose.POINT
    elif extended["index"] and extended["middle"] and folded["ring"] and folded["pinky"]:
        pose = Pose.TWO

    center, pointer = anchors(hand)
    return Shape(
        pose=pose,
        extended=extended,
        folded=folded,
        pinch=pinch,
        palm=palm,
        center=center,
        pointer=pointer,
        metrics=metrics,
    )


# ───────────────────────── qualidade do quadro ─────────────────────────


@dataclass(frozen=True)
class Quality:
    score: float  # confiança do MediaPipe
    inside: float  # fração dos pontos dentro do quadro
    reason: str | None = None  # por que o quadro foi descartado ("confiança", "borda", "salto")

    @property
    def ok(self) -> bool:
        return self.reason is None

    @property
    def value(self) -> float:
        return min(self.score, self.inside)


def hand_quality(hand: Hand, tuning: Tuning | None = None, previous_palm: float | None = None) -> Quality:
    """How trustworthy one detection is; reason is set when the frame should be ignored."""
    tuning = tuning or DEFAULT_TUNING
    xy = np.asarray(hand.points, dtype=float)[:, :2]
    inside = float(np.mean(np.all((xy >= 0.0) & (xy <= 1.0), axis=1)))
    score = float(hand.score)
    reason = None
    if score < tuning.min_score:
        reason = "confiança"
    elif inside < tuning.min_inside:
        reason = "borda"
    elif previous_palm and abs(palm_size(hand) / previous_palm - 1.0) > tuning.max_palm_jump:
        reason = "salto"
    return Quality(score=score, inside=inside, reason=reason)

def refine(shape: Shape) -> Shape:
    """Poses dos gestos novos que o classify deixa como ambíguas (três dedos, rock)."""
    if shape.pose != Pose.NONE:
        return shape
    extended, folded = shape.extended, shape.folded
    if extended["index"] and extended["middle"] and extended["ring"] and folded["pinky"]:
        return replace(shape, pose=Pose.THREE)
    if extended["index"] and extended["pinky"] and folded["middle"] and folded["ring"]:
        return replace(shape, pose=Pose.ROCK)
    return shape


def is_ok_sign(shape: Shape) -> bool:
    """👌: pinça com médio, anelar e mindinho esticados (a pinça do mouse aceita qualquer mão)."""
    return shape.pose == Pose.PINCH and all(shape.extended[f] for f in ("middle", "ring", "pinky"))


# ───────────────────────── suavização ─────────────────────────


class OneEuroFilter:
    """One Euro filter (Casiez et al.): smooths jitter at rest, follows fast moves with little lag."""

    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.0, d_cutoff: float = 1.0) -> None:
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self.reset()

    def reset(self) -> None:
        self._t: float | None = None
        self._x = 0.0
        self._dx = 0.0

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        tau = 1.0 / (2 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def __call__(self, t: float, x: float, scale: float = 1.0) -> float:
        """Filtered x; `scale` divides the speed that opens the filter (palm size relative to normal)."""
        if self._t is None or t <= self._t:
            self._t, self._x, self._dx = t, x, 0.0
            return x
        dt = t - self._t
        dx = (x - self._x) / dt
        self._dx += self._alpha(self.d_cutoff, dt) * (dx - self._dx)
        cutoff = self.min_cutoff + self.beta * abs(self._dx) / max(scale, 1e-6)
        self._x += self._alpha(cutoff, dt) * (x - self._x)
        self._t = t
        return self._x


class Filter2D:
    def __init__(self, min_cutoff: float, beta: float) -> None:
        self._x = OneEuroFilter(min_cutoff, beta)
        self._y = OneEuroFilter(min_cutoff, beta)

    def reset(self) -> None:
        self._x.reset()
        self._y.reset()

    def __call__(self, t: float, point: tuple[float, float], scale: float = 1.0) -> tuple[float, float]:
        return self._x(t, point[0], scale), self._y(t, point[1], scale)


class LandmarkFilter:
    """One Euro filter over the 21 points of a hand (and its world points), vectorized.

    Each point gets its own cutoff from its own speed, measured in palms per second: a finger
    closing opens the filter for that finger at once, while the still ones keep the jitter out.
    """

    def __init__(self, min_cutoff: float = 3.0, beta: float = 0.6, d_cutoff: float = 1.0) -> None:
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self.reset()

    def reset(self) -> None:
        self._t: float | None = None
        self._x: np.ndarray | None = None
        self._dx: np.ndarray | None = None
        self._world: np.ndarray | None = None

    def __call__(self, t: float, hand: Hand) -> Hand:
        points = np.asarray(hand.points, dtype=float)
        world = None if hand.world is None else np.asarray(hand.world, dtype=float)
        if self._t is None or self._x is None or t <= self._t or self._x.shape != points.shape:
            self._t, self._x, self._dx, self._world = t, points.copy(), np.zeros_like(points), world
            return hand
        dt = t - self._t
        palm = palm_size(hand)
        dx = (points - self._x) / dt
        self._dx = self._dx + OneEuroFilter._alpha(self.d_cutoff, dt) * (dx - self._dx)
        speed = np.linalg.norm(self._dx[:, :2] * (hand.aspect, 1.0), axis=1) / palm  # palmas/s
        cutoff = self.min_cutoff + self.beta * speed
        alpha = (1.0 / (1.0 + (1.0 / (2 * math.pi * cutoff)) / dt))[:, None]
        self._x = self._x + alpha * (points - self._x)
        if world is not None:
            self._world = world if self._world is None else self._world + alpha * (world - self._world)
        else:
            self._world = None
        self._t = t
        return replace(hand, points=self._x.copy(), world=None if self._world is None else self._world.copy())


# ───────────────────────── máquina de estados ─────────────────────────


def dominant_direction(dx: float, dy: float, current: str | None = None) -> str:
    """'left'/'right'/'up'/'down' of a movement, keeping the current axis unless the other clearly wins."""
    horizontal = "right" if dx > 0 else "left"
    vertical = "down" if dy > 0 else "up"
    ax, ay = abs(dx), abs(dy)
    if current in ("left", "right") and ax >= ay * 0.75:
        return horizontal
    if current in ("up", "down") and ay >= ax * 0.75:
        return vertical
    return horizontal if ax > ay else vertical
