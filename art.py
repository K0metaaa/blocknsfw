import cv2
from imgutils.validate import anime_rating_score
from PIL import Image


def r18_score(data) -> float:
    """data: байты картинки или кадр OpenCV. Возвращает оценку 18+ для рисунка."""
    if isinstance(data, bytes):
        import numpy as np
        data = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    image = Image.fromarray(cv2.cvtColor(data, cv2.COLOR_BGR2RGB))
    return float(anime_rating_score(image)["r18"])
