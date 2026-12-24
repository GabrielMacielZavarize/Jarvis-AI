"""Presença (PRS-25): o rosto. Modelos do MediaPipe e do SFace, o cadastro do dono (OwnerProfile) e o sensor que reconhece quem está na frente da câmera."""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from jarvis.core import secure_file
from jarvis.vision.presence_base import (
    DETECT_WIDTH,
    DETECTOR_MODEL,
    LANDMARKER_MODEL,
    PROFILE_PATH,
    SFACE_MODEL,
)

logger = logging.getLogger("jarvis-presence")

# ───────────────────────── reconhecimento do dono ─────────────────────────

# Embeddings de rosto locais: o MediaPipe acha o rosto e os pontos (olhos, nariz, cantos da
# boca), o rosto é alinhado no molde 112x112 do ArcFace e o SFace (OpenCV, já vem no
# opencv-contrib) gera um vetor de 128 números. Mesma pessoa ≈ 0,6-1,0 de similaridade;
# outra pessoa ≈ 0-0,3.
ARCFACE_TEMPLATE = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]],
    dtype=np.float32,
)

# Pontos da malha do Face Landmarker: olho à esquerda da imagem, olho à direita, ponta do
# nariz e cantos da boca (na ordem do molde).
EYE_LEFT, EYE_RIGHT, NOSE_TIP, MOUTH_LEFT, MOUTH_RIGHT = (33, 133), (362, 263), 1, 61, 291

MATCH_THRESHOLD = 0.363  # limite de similaridade do cosseno recomendado para o SFace

ENROLL_SAMPLES = 30

MAX_EMBEDDINGS = 30


def _unit(vector: np.ndarray) -> np.ndarray:
    vector = np.asarray(vector, dtype=np.float32).ravel()
    norm = float(np.linalg.norm(vector))
    if norm <= 1e-9:
        raise ValueError("Embedding vazio.")
    return vector / norm


@dataclass(frozen=True, slots=True)
class OwnerProfile:
    """Embeddings do rosto do dono (sem imagem). Serve para não dar boas-vindas a outra pessoa
    e anotar quem apareceu; não é uma trava de segurança (o bloqueio do Windows é)."""

    embeddings: np.ndarray  # (N, 128), cada linha com norma 1
    threshold: float = MATCH_THRESHOLD

    def similarity(self, embedding: np.ndarray) -> float:
        return float(np.max(self.embeddings @ _unit(embedding)))

    def matches(self, embedding: np.ndarray) -> bool:
        return self.similarity(embedding) >= self.threshold

    @classmethod
    def from_samples(cls, samples: list[np.ndarray], threshold: float = MATCH_THRESHOLD) -> OwnerProfile:
        if len(samples) < 5:
            raise ValueError("Poucas amostras do rosto.")
        vectors = np.stack([_unit(sample) for sample in samples])
        mean = _unit(vectors.mean(axis=0))
        if float(np.median(vectors @ mean)) < 0.5:
            raise ValueError("As amostras não parecem ser da mesma pessoa (havia mais alguém na frente da câmera?).")
        step = max(1, len(vectors) // MAX_EMBEDDINGS)
        return cls(embeddings=vectors[::step][:MAX_EMBEDDINGS], threshold=threshold)

    def save(self, path: Path = PROFILE_PATH) -> None:
        data = {
            "version": 2,
            "model": "sface-2021dec",
            "created": dt.datetime.now().isoformat(timespec="seconds"),
            "threshold": self.threshold,
            "embeddings": np.round(self.embeddings, 5).tolist(),
        }
        # Biometria: criptografada com o DPAPI no Windows; fora dele, cofre do sistema ou arquivo 0600.
        secure_file.write_json(path, data)

    @classmethod
    def load(cls, path: Path = PROFILE_PATH) -> OwnerProfile | None:
        try:
            data = secure_file.read_json(path)
            embeddings = np.asarray(data["embeddings"], dtype=np.float32)
            threshold = float(data.get("threshold", MATCH_THRESHOLD))
        except FileNotFoundError:
            return None
        except secure_file.SecretError as exc:
            logger.warning("Cadastro do rosto não abre aqui (%s); refaça com python presence.py --enroll.", exc)
            return None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.warning("Cadastro do rosto ilegível em %s; refaça com python presence.py --enroll.", path.name)
            return None
        if data.get("model") != "sface-2021dec" or embeddings.ndim != 2 or embeddings.shape[1] != 128:
            logger.warning("Cadastro do rosto de outra versão; refaça com python presence.py --enroll.")
            return None
        return cls(embeddings=embeddings / np.linalg.norm(embeddings, axis=1, keepdims=True), threshold=threshold)


# ───────────────────────── sensor (MediaPipe + SFace) ─────────────────────────


@dataclass(frozen=True, slots=True)
class Sighting:
    faces: int = 0
    # Com o rosto cadastrado: algum rosto é o do dono? None sem cadastro (qualquer rosto vale).
    owner: bool | None = None
    similarity: float | None = None

    @property
    def present(self) -> bool:
        return self.owner if self.owner is not None else self.faces > 0


class Sensor(Protocol):
    recognizes: bool

    def look(self, frame: np.ndarray) -> Sighting: ...

    def close(self) -> None: ...


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_model(model: tuple[str, str, Path]) -> Path:
    """Baixa um modelo uma vez (.cache/, fora do git) e confere o hash."""
    url, sha256, path = model
    if path.exists() and _sha256(path) == sha256:
        return path
    import requests

    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    logger.info("Baixando o modelo %s...", path.name)
    with requests.get(url, stream=True, timeout=30) as response:
        response.raise_for_status()
        with partial.open("wb") as handle:
            for chunk in response.iter_content(1 << 16):
                handle.write(chunk)
    if _sha256(partial) != sha256:
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"O modelo {path.name} baixado não confere com o hash esperado; nada foi usado.")
    partial.replace(path)
    return path


def _small(frame: np.ndarray, square: bool = False) -> np.ndarray:
    """Cópia reduzida em RGB (o quadro do hub é compartilhado e somente leitura).

    ``square`` recorta o centro: o detector de curta distância enxerga um quadrado de 128 px, e
    num quadro 16:9 inteiro o rosto de quem está sentado ao notebook fica pequeno demais.
    """
    import cv2

    height, width = frame.shape[:2]
    if square and width > height:
        left = (width - height) // 2
        frame = frame[:, left : left + height]
        height, width = frame.shape[:2]
    if width > DETECT_WIDTH:
        frame = cv2.resize(frame, (DETECT_WIDTH, int(height * DETECT_WIDTH / width)), interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))


class FaceSensor:
    """MediaPipe Face Detector (BlazeFace, curta distância) em todo quadro e, com rosto
    cadastrado, Face Landmarker + SFace para conferir se é o dono (só quando há rosto)."""

    def __init__(self, profile: OwnerProfile | None = None, *, embeddings: bool | None = None) -> None:
        import mediapipe as mp
        from mediapipe.tasks.python import BaseOptions, vision

        self._mp = mp
        self.profile = profile
        self.recognizes = profile is not None
        self._detector = vision.FaceDetector.create_from_options(
            vision.FaceDetectorOptions(
                base_options=BaseOptions(model_asset_path=str(ensure_model(DETECTOR_MODEL))),
                running_mode=vision.RunningMode.IMAGE,
                min_detection_confidence=0.5,
            )
        )
        self._landmarker = None
        self._recognizer = None
        if embeddings if embeddings is not None else profile is not None:
            import cv2

            self._landmarker = vision.FaceLandmarker.create_from_options(
                vision.FaceLandmarkerOptions(
                    base_options=BaseOptions(model_asset_path=str(ensure_model(LANDMARKER_MODEL))),
                    running_mode=vision.RunningMode.IMAGE,
                    num_faces=2,
                    min_face_detection_confidence=0.5,
                )
            )
            self._recognizer = cv2.FaceRecognizerSF.create(str(ensure_model(SFACE_MODEL)), "")

    def _count(self, rgb: np.ndarray) -> int:
        result = self._detector.detect(self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb))
        return len(result.detections or [])

    def embeddings(self, rgb: np.ndarray) -> list[np.ndarray]:
        """Um embedding (norma 1) por rosto da imagem RGB."""
        if self._landmarker is None or self._recognizer is None:
            return []
        import cv2

        height, width = rgb.shape[:2]
        result = self._landmarker.detect(self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb))
        bgr = None
        found = []
        for face in result.face_landmarks or []:
            def point(index: int) -> np.ndarray:
                return np.array([face[index].x * width, face[index].y * height])

            points = np.array(
                [
                    (point(EYE_LEFT[0]) + point(EYE_LEFT[1])) / 2,
                    (point(EYE_RIGHT[0]) + point(EYE_RIGHT[1])) / 2,
                    point(NOSE_TIP),
                    point(MOUTH_LEFT),
                    point(MOUTH_RIGHT),
                ],
                dtype=np.float32,
            )
            matrix, _ = cv2.estimateAffinePartial2D(points, ARCFACE_TEMPLATE)
            if matrix is None:
                continue
            if bgr is None:
                bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            aligned = cv2.warpAffine(bgr, matrix, (112, 112))
            try:
                found.append(_unit(self._recognizer.feature(aligned)))
            except ValueError:
                continue
        return found

    def look(self, frame: np.ndarray) -> Sighting:
        # Primeiro o centro (quem está sentado ao PC); sem rosto ali, o quadro inteiro.
        rgb = _small(frame, square=True)
        faces = self._count(rgb)
        if not faces:
            rgb = _small(frame)
            faces = self._count(rgb)
        if not faces or self.profile is None:
            return Sighting(faces=faces, owner=None if self.profile is None else False)
        scores = [self.profile.similarity(embedding) for embedding in self.embeddings(rgb)]
        if not scores:
            return Sighting(faces=faces, owner=False)
        best = max(scores)
        return Sighting(faces=faces, owner=best >= self.profile.threshold, similarity=best)

    def close(self) -> None:
        for task in (self._detector, self._landmarker):
            if task is not None:
                try:
                    task.close()
                except Exception:
                    logger.debug("Falha ao fechar o MediaPipe.", exc_info=True)


def default_sensor() -> FaceSensor:
    return FaceSensor(OwnerProfile.load())
