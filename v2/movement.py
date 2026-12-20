import cv2
import numpy as np


def reduced(gray):
    return cv2.resize(gray, (640, 360), interpolation=cv2.INTER_AREA)


def cpu_mask(previous, current, threshold):
    def blur(image):
        return cv2.GaussianBlur(image, (3, 3), 0, borderType=cv2.BORDER_REPLICATE)
    delta = cv2.absdiff(blur(current), blur(previous))
    mask = cv2.compare(delta, threshold, cv2.CMP_GT)
    for morph in (cv2.erode, cv2.dilate, cv2.dilate, cv2.erode):
        mask = morph(mask, None, borderType=cv2.BORDER_REPLICATE)
    return mask


def refine(gray, mask, boxes, limits):
    """Localize a moving ball inside its YOLO box using original grayscale pixels."""
    estimates = []
    for box in boxes:
        if box["label"] != "ball":
            estimates.append(box)
            continue
        x1,y1,x2,y2 = box["xyxy"]
        a,b = max(0,int(x1)),max(0,int(y1))
        c,d = min(gray.shape[1],int(np.ceil(x2))),min(gray.shape[0],int(np.ceil(y2)))
        region = gray[b:d,a:c]
        support = mask[b//2:(d+1)//2, a//2:(c+1)//2]
        if region.size == 0 or not np.any(support):
            continue
        if np.ptp(region) < limits["min_dynamic_range"]:
            estimates.append(dict(box,source="motion_supported_yolo"))
            continue
        _, binary = cv2.threshold(region,0,255,cv2.THRESH_BINARY|cv2.THRESH_OTSU)
        contours, _ = cv2.findContours(binary,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            area = cv2.contourArea(contour)
            perimeter = cv2.arcLength(contour,True)
            if not limits["min_area"] <= area <= limits["max_area"] or perimeter == 0:
                continue
            if 4*np.pi*area/(perimeter*perimeter) < limits["min_circularity"]:
                continue
            xx,yy,w,h = cv2.boundingRect(contour)
            if min(w,h)<limits["min_extent"] or max(w,h)>limits["max_extent"] or max(w,h)/min(w,h)>limits["max_aspect"]:
                continue
            candidates.append([a+xx,b+yy,a+xx+w,b+yy+h])
        if len(candidates) == 1:
            estimates.append(dict(box, xyxy=candidates[0], source="motion_gray_roi", detector_xyxy=box["xyxy"]))
        else:
            estimates.append(dict(box,source="motion_supported_yolo"))
    return estimates
