"""Bounded OCR subprocess. Only CLEAN, integrity-checked bytes enter this process.
No network document transmission, no raw OCR text in logs or persistent output.
"""
import base64
import io
import json
import re
import sys
import unicodedata
from datetime import date

READER_VERSION = 15

def name_label(line):
    """Repair OCR of a printed field label, never a person's name.

    Small bilingual labels often lose the slash or a few glyphs under the
    security pattern. Compare only with the fixed label vocabulary.
    """
    compact = norm(line)
    # Exact Basque field labels are vocabulary, not candidate-name repairs.
    basque = {'NOMBREIZENA': 'given', 'IZENA': 'given',
              'APELLIDOSABIZENAK': 'family', 'ABIZENAK': 'family'}
    if compact in basque:
        return basque[compact]
    labels = {'NOMBRE': 'given', 'NOMBRENOM': 'given',
        'APELLIDOS': 'family', 'COGNOMS': 'family', 'APELLIDOSCOGNOMS': 'family'}
    if compact in labels:
        return labels[compact]
    if len(compact) < 6 or not compact.isalpha():
        return None
    matches = set()
    for label, role in labels.items():
        limit = int(len(label)*.28)
        if abs(len(label)-len(compact)) > limit:
            continue
        row = list(range(len(label)+1))
        for i, char in enumerate(compact, 1):
            previous, row = row, [i]
            for j, other in enumerate(label, 1):
                row.append(min(row[-1]+1, previous[j]+1, previous[j-1]+(char != other)))
        if row[-1] <= limit:
            matches.add(role)
    return matches.pop() if len(matches) == 1 else None

def labelled_person_tokens(text):
    """Read bounded, labelled name blocks, including compound surnames.

    Bilingual DNI labels and a surname on two lines are normal layouts.
    Never search the whole document for the expected person's words.
    """
    stop = re.compile(r'^(?:SEXO|NACIONALIDAD|NACIMIENTO|EMISION|VALIDEZ|'
        r'CADUCIDAD|NUM(?:ERO)?[ .]*SOPORTE|DOMICILIO|DNI|DOCUMENTO|'
        r'NOMBRE|APELLIDOS)\b')
    blocks = {'given': [], 'family': []}
    active = None
    for line in text.splitlines():
        line = line.strip()
        header = name_label(line)
        if header:
            active = header
            continue
        if active and (stop.match(line) or not re.fullmatch(r'[A-Z]+(?:[ \t]+[A-Z]+)*', line)
                       or len(blocks[active]) >= 3):
            active = None
        if active:
            blocks[active].append(line)
    if not all(blocks.values()):
        return []
    return ' '.join(blocks['family'] + blocks['given']).split()

def orientation_score(result):
    """Choose readable layout independently of the candidate's expected data."""
    text = '\n'.join(result.txts or [])
    labels = sum(bool(re.search(r'\b'+word+r'\b', text, re.I))
                 for word in ('NOMBRE', 'APELLIDOS', 'VALIDEZ', 'DOMICILIO', 'NACIMIENTO'))
    mrz = bool(re.search(r'(?:^|\n)[A-Z]+(?:<[A-Z]+)*<<[A-Z]+<*', text))
    confidence = sum(result.scores)/len(result.scores) if result.scores is not None and len(result.scores) else 0
    td1 = sum(bool(re.match(r'(?:I[<D]ESP[A-Z0-9]{15,}|[0-9]{7}[MF<][0-9]{7}[A-Z]{3})', re.sub(r'\s', '', line))) for line in text.upper().splitlines())
    return (td1, int(mrz), labels, float(confidence))

def layout_text(result):
    """Associate a separate expiry value geometrically, never by OCR line order.

    DNI emission and expiry labels share a row. Reading the next text line can
    silently pick emission instead. Ambiguous or low-confidence boxes fail closed.
    """
    texts = list(result.txts or [])
    boxes = getattr(result, 'boxes', None)
    if boxes is None:
        return '\n'.join(texts)
    date_pattern = r'\d{2}[ ./-]\d{2}[ ./-]\d{4}'
    labels = [i for i,t in enumerate(texts) if re.fullmatch(
        r'\s*(?:VALIDEZ|CADUCIDAD|EXPIRY|VALIDITY)(?:\s*/\s*[A-Z]+)*\s*', t, re.I)]
    for i in labels:
        texts[i] = 'CAMPO DE FECHA'
        b = boxes[i]; x = min(p[0] for p in b); y = max(p[1] for p in b)
        width = max(p[0] for p in b)-x; height = y-min(p[1] for p in b)
        candidates = []
        for j,t in enumerate(result.txts):
            if not re.fullmatch(date_pattern, t.strip()): continue
            q = boxes[j]; left = min(p[0] for p in q); top = min(p[1] for p in q)
            if abs(left-x) <= width*.25 and -height*.5 <= top-y <= height*1.5:
                candidates.append(j)
        scores = result.scores
        if len(candidates)==1 and scores is not None and float(scores[i])>=.8 and float(scores[candidates[0]])>=.8:
            texts.append('VALIDEZ '+result.txts[candidates[0]].strip())
    # OCR can split one TD1 line into several adjacent boxes. Reassemble only
    # observed MRZ rows, preserving every recognised character and check digit.
    rows = []
    for j, value in enumerate(result.txts):
        value = re.sub(r'\s', '', value.upper())
        if not re.fullmatch(r'[A-Z0-9<]+', value): continue
        q = boxes[j]; left = min(p[0] for p in q); top = min(p[1] for p in q)
        bottom = max(p[1] for p in q); center = (top+bottom)/2
        row = next((r for r in rows if abs(r['y']-center) < min(r['h'], bottom-top)*.45), None)
        if row is None:
            row = {'y': center, 'h': bottom-top, 'parts': []}; rows.append(row)
        row['parts'].append((left, value))
    for row in sorted(rows, key=lambda r:r['y']):
        line = ''.join(value for _,value in sorted(row['parts']))
        if '<' in line and len(row['parts']) > 1: texts.append(line)
    return '\n'.join(texts)

def norm(value):
    return re.sub(r'[^A-Z0-9]', '', ''.join(c for c in unicodedata.normalize('NFKD', str(value).upper()) if not unicodedata.combining(c)))

def mrz_expiry(text, birth):
    # TD1 dates have fixed positions and individual check digits. Padding after
    # nationality may be fragmented by OCR; it cannot supply or alter date digits.
    # Forms do not collect birth dates; when one is supplied it must still match.
    def check(value):
        return str(sum((int(c) if c.isdigit() else ord(c)-55 if c.isalpha() else 0)*[7,3,1][i%3] for i,c in enumerate(value))%10)
    try: expected=date.fromisoformat(birth).strftime('%y%m%d')
    except (ValueError,TypeError):
        if birth: return False
        expected = None
    for line in text.upper().splitlines():
        line=re.sub(r'\s','',line)
        if not re.fullmatch(r'\d{7}[MF<]\d{7}[A-Z]{3}[A-Z0-9<>]{0,12}',line):continue
        if (expected is not None and line[:6]!=expected) or check(line[:6])!=line[6] or check(line[8:14])!=line[14]:continue
        try:
            birth_candidates = [date(c+int(line[:2]), int(line[2:4]), int(line[4:6])) for c in (1900,2000)]
            if not any(0 <= (date.today()-v).days <= 120*366 for v in birth_candidates): continue
            yy,mm,dd=int(line[8:10]),int(line[10:12]),int(line[12:14])
            today=date.today()
            candidates=[date(c+yy,mm,dd) for c in (1900,2000,2100)]
            if any(today<=v and (v-today).days<=20*366 for v in candidates):return True
        except ValueError:continue
    return False

def mrz_personal_numbers(text):
    numbers = set()
    for line in text.upper().splitlines():
        compact = re.sub(r'\s', '', line)
        current = re.fullmatch(r'I[<D]ESP[A-Z0-9]{9}\d([0-9XYZ]\d{7}[A-Z])<*', compact)
        older = re.fullmatch(r'I[<D]ESP(\d{8}[A-Z])\d<+', compact)
        if current or older:
            numbers.add((current or older)[1])
    return numbers


def evaluate_text(text, confidence, profile):
    compact=norm(text)
    company=profile.get('subject_type')=='PJ'
    identity=bool(re.search(r'DOCUMENTO\s+NACIONAL|IDENTITY\s+CARD|IDESP|\bDNI\b',text,re.I))
    fiscal=bool(re.search(r'IDENTIFICACI[ÓO]N\s+FISCAL|NIF\s+(?:DEFINITIVO|PROVISIONAL)|AGENCIA\s+TRIBUTARIA',text,re.I))
    name=profile.get('representative' if company else 'full_name','')
    number=norm(profile.get('representative_id' if company else 'tax_id',''))
    tokens=re.findall(r'[A-Z]+',unicodedata.normalize('NFKD',name.upper()).encode('ascii','ignore').decode())
    upper=unicodedata.normalize('NFKD',text.upper()).encode('ascii','ignore').decode()
    # A combined PDF must establish both sides, not merely contain a name and ID.
    # These are observed layout markers; never manufacture missing reverse data.
    labels = {name_label(line.strip()) for line in upper.splitlines()}
    mrz_lines = [re.sub(r'\s', '', line) for line in upper.splitlines()]
    front_present = {'given', 'family'}.issubset(labels)
    reverse_present = ((bool(mrz_personal_numbers(text))
        or any(re.fullmatch(r'I[<D]ESP[A-Z0-9]{15,19}<*', line) for line in mrz_lines))
        and any(re.fullmatch(r'\d{7}[MF<]\d{7}[A-Z]{3}[A-Z0-9<>]{0,12}', line) for line in mrz_lines)
        and any(re.fullmatch(r'[A-Z]+(?:<[A-Z]+)*<<[A-Z]+(?:<[A-Z]+)*<*', line) for line in mrz_lines))
    mrz=re.search(r'(?:^|\n)\s*([A-Z]+(?:<[A-Z]+)*)<<([A-Z]+(?:<[A-Z]+)*)',upper)
    detected=[]
    detected=labelled_person_tokens(upper)
    # Prefer the explicitly labelled front fields. Security backgrounds can
    # corrupt the reverse MRZ even when the front fields read clearly.
    if not detected and mrz:detected=re.findall(r'[A-Z]+',mrz[1]+' '+mrz[2])
    name_matches=len(tokens)>=2 and sorted(tokens)==sorted(detected)
    valid_number=False
    if re.fullmatch(r'\d{8}[A-Z]',number):
        valid_number='TRWAGMYFPDXBNJZSQVHLCKE'[int(number[:8])%23]==number[-1]
    elif re.fullmatch(r'[XYZ]\d{7}[A-Z]',number):
        valid_number='TRWAGMYFPDXBNJZSQVHLCKE'[int(str('XYZ'.index(number[0]))+number[1:8])%23]==number[-1]
    expiry=False
    # Explicit expiry labels only: never infer validity from an arbitrary date.
    m=re.search(r'(?:VALIDEZ|CADUCIDAD|EXPIRY|VALIDITY)[^\d]{0,35}(\d{2})[ ./-](\d{2})[ ./-](\d{4})',text,re.I)
    if m:
        try:expiry=date(int(m[3]),int(m[2]),int(m[1]))>=date.today()
        except ValueError:pass
    birth=profile.get('birth_date','')
    if not expiry and not company:expiry=mrz_expiry(text,birth)
    try:
        b=date.fromisoformat(birth);birth_matches=any(v in compact for v in (b.strftime('%d%m%Y'),b.strftime('%Y%m%d'),b.strftime('%y%m%d')))
    except ValueError:birth_matches=False
    company_number=norm(profile.get('company_tax_id',''))
    company_name=norm(profile.get('company_name',''))
    fictitious=bool(re.search(r'FICTICIO|SIN\s+VALIDEZ|SPECIMEN|\bSAMPLE\b',text,re.I))
    # OCR may split printed digits into separate boxes/spaces. Join only a
    # bounded candidate on the same line; never substitute letters or digits.
    observed_ids={norm(v) for v in re.findall(
        r'(?<![A-Z0-9])(?:[0-9][ \t]*){8}[A-Z](?![A-Z0-9])|'
        r'(?<![A-Z0-9])[XYZ][ \t]*(?:[0-9][ \t]*){7}[A-Z](?![A-Z0-9])', upper)}
    return {'reader_version':READER_VERSION,'confidence':round(float(confidence),3),'legible':len(compact)>=40 and confidence>=.8,
        'identity':identity,'fiscal':fiscal,'name_matches':name_matches,'number_matches':valid_number and observed_ids=={number},
        'birth_matches':birth_matches if not company else True,'expiry_read_and_valid':expiry,
        'company_matches':bool(company_number and company_name and company_number in compact and company_name in compact),
        'fictitious':fictitious,'front_present':front_present,'reverse_present':reverse_present}

def bound_recognition_width(engine):
    """Bound wide-line tensors on the pinned RapidOCR 3.10 recognizer.

    Recognition otherwise expands width without limit for detected security
    patterns and footer lines. Keep the entire line, resized to at most 768px.
    """
    recognizer = engine._load_rec_model()
    resize = recognizer.resize_norm_img
    def bounded_resize(image, max_wh_ratio):
        return resize(image, min(max_wh_ratio, 16.0))
    recognizer.resize_norm_img = bounded_resize
    return engine


def create_engine(identity_mode=True):
    import onnxruntime
    onnxruntime.disable_telemetry_events()
    from rapidocr import RapidOCR, ModelType, OCRVersion, LangRec
    # Pin compact models: upstream defaults may change to a larger model.
    # One crop at a time prevents a batch of long lines exhausting WEB memory.
    engine = RapidOCR(params={'Global.log_level':'error','Global.max_side_len':960,
        'Det.model_type':ModelType.MOBILE,'Det.ocr_version':OCRVersion.PPOCRV4,
        'Det.limit_side_len':640,'Det.limit_type':'max',
        'Rec.model_type':ModelType.SMALL if identity_mode else ModelType.MOBILE,
        'Rec.ocr_version':OCRVersion.PPOCRV6 if identity_mode else OCRVersion.PPOCRV5,
        'Rec.lang_type':LangRec.CH if identity_mode else LangRec.LATIN,
        'Rec.rec_batch_num':1,'Cls.cls_batch_num':1,
        'EngineConfig.onnxruntime.enable_cpu_mem_arena':False,
        'EngineConfig.onnxruntime.intra_op_num_threads':1,'EngineConfig.onnxruntime.inter_op_num_threads':1})
    return bound_recognition_width(engine) if identity_mode else engine

def identity_page_regions(image):
    """Locate substantial non-white photo regions on a bounded page preview.

    Geometry only: no candidate names or identity numbers influence cropping.
    At most four crops are rendered and recognised sequentially at <=960px.
    Text-only pages and ambiguous dense layouts retain the whole-page path.
    """
    import cv2
    import numpy as np
    pixels = np.asarray(image.convert('RGB'))
    mask = (pixels.min(axis=2) < 240).astype('uint8') * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), dtype='uint8'))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    width, height = image.size
    regions = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if cv2.contourArea(contour) < width * height * .015 or min(w, h) < 40:
            continue
        margin = 6
        regions.append((max(0, x-margin), max(0, y-margin),
                        min(width, x+w+margin), min(height, y+h+margin)))
    # The MRZ can be separated from the photo background by white space.
    # Include nearby observed ink, and collapse overlapping photo contours so
    # the same printed name is never recognised twice.
    for _ in range(4):
        expanded = []
        for left, top, right, bottom in regions:
            reach = min(right-left, bottom-top) * .25
            nearby = []
            for contour in contours:
                x, y, w, h = cv2.boundingRect(contour)
                if w*h < 64 or max(w, h) < 8:
                    continue
                gap = max(left-(x+w), x-right, top-(y+h), y-bottom, 0)
                substantial = cv2.contourArea(contour) >= width*height*.015 and min(w,h) >= 40
                if gap <= reach and (not substantial or gap == 0):
                    nearby.append((max(0,x-6), max(0,y-6),
                                   min(width,x+w+6), min(height,y+h+6)))
            bounds = [(left,top,right,bottom)] + nearby
            expanded.append((min(b[0] for b in bounds), min(b[1] for b in bounds),
                             max(b[2] for b in bounds), max(b[3] for b in bounds)))
        merged = []
        for box in expanded:
            for i, other in enumerate(merged):
                if max(box[0],other[0]) <= min(box[2],other[2]) and max(box[1],other[1]) <= min(box[3],other[3]):
                    merged[i] = (min(box[0],other[0]), min(box[1],other[1]),
                                 max(box[2],other[2]), max(box[3],other[3]))
                    break
            else:
                merged.append(box)
        if merged == regions:
            break
        regions = merged
    area = sum((r-l)*(b-t) for l,t,r,b in regions)
    if not 1 <= len(regions) <= 4 or area >= width*height*.85:
        return [(0, 0, width, height)]
    return sorted(regions, key=lambda box: (box[1], box[0]))


def read_bytes(data,profile,engine=None,return_text=False,prefer_pdf_text=False):
    import cv2
    cv2.setNumThreads(1)
    import numpy as np
    from PIL import Image, ImageOps
    texts=[];scores=[];alternatives=[]
    def scan(image, collect=True):
        nonlocal engine
        if engine is None:
            engine=create_engine(identity_mode=not prefer_pdf_text)
        image.thumbnail((960,960))
        if prefer_pdf_text:
            result = engine(np.array(image.convert('RGB')), return_word_box=True)
        else:
            # A photo embedded in a PDF can be sideways just like a phone JPEG.
            # Choose its orientation from the observed layout, not expected names.
            from types import SimpleNamespace
            result = None
            for angle in (0, 90, 180, 270):
                rotated = image.rotate(angle, expand=True)
                try: candidate = engine(np.array(rotated.convert('RGB')))
                finally: rotated.close()
                if result is None or orientation_score(candidate) > orientation_score(result):
                    result = SimpleNamespace(txts=candidate.txts, scores=candidate.scores, boxes=candidate.boxes)
                del candidate
                if sys.platform == 'linux':
                    import gc, ctypes
                    gc.collect()
                    try: ctypes.CDLL(None).malloc_trim(0)
                    except AttributeError: pass
        if collect:
            if prefer_pdf_text:
                texts.extend(result.txts if result.txts is not None else [])
            else:
                texts.append(layout_text(result))
            scores.extend(float(s) for s in (result.scores if result.scores is not None else []))
        return result
    if data.startswith(b'%PDF-'):
        import pypdfium2 as pdfium
        with pdfium.PdfDocument(data) as pdf:
            if prefer_pdf_text and len(pdf)<=100:
                from admission_pdf_reader import read_scanned_page
                pages=[]; page_scores=[]; scanned=0
                for index, page in enumerate(pdf):
                    tp=page.get_textpage()
                    try:page_text=tp.get_text_range()
                    finally:
                        tp.close()
                    try:
                        if len(norm(page_text)) > 100:
                            pages.append(page_text); page_scores.append(1.0)
                        else:
                            scanned += 1
                            if scanned > 100:raise ValueError('page_limit')
                            # A separate PDFium document releases decoded photo
                            # caches after each page instead of retaining all scans.
                            raster_pdf = pdfium.PdfDocument(data)
                            raster_page = raster_pdf[index]
                            def release_raster():
                                raster_page.close(); raster_pdf.close()
                            try:text, confidence=read_scanned_page(raster_page, lambda image: scan(image, False), release=release_raster)
                            finally:release_raster()
                            pages.append(text);page_scores.extend(confidence)
                            if sys.platform == 'linux':
                                import gc, ctypes
                                gc.collect()
                                try:ctypes.CDLL(None).malloc_trim(0)
                                except AttributeError:pass
                    finally:
                        page.close()
                return '\f'.join(pages),page_scores
            if len(pdf)>10:raise ValueError('page_limit')
            for page in pdf:
                width,height=page.get_size()
                bitmap=page.render(scale=min(2,960/max(width,height)),limit_image_cache=True)
                image=bitmap.to_pil()
                preview_width, preview_height = image.size
                regions = identity_page_regions(image)
                image.close(); bitmap.close()
                for left, top, right, bottom in regions:
                    crop = (left/preview_width*width, (preview_height-bottom)/preview_height*height,
                            (preview_width-right)/preview_width*width, top/preview_height*height)
                    region_width = (right-left)/preview_width*width
                    region_height = (bottom-top)/preview_height*height
                    bitmap = page.render(scale=min(4, 960/max(region_width, region_height)),
                                         crop=crop, limit_image_cache=True)
                    image = bitmap.to_pil()
                    try: scan(image)
                    finally: image.close(); bitmap.close()
                if len(pdf)<=2 and not return_text:
                    for crop in ((0,0,width/2,0),(width/2,0,0,0)):
                        bitmap=page.render(scale=min(2,1800/max(width/2,height)),crop=crop,limit_image_cache=True)
                        image=bitmap.to_pil();result=scan(image)
                        alternatives.append(evaluate_text('\n'.join(result.txts or []),sum(result.scores)/len(result.scores) if result.scores is not None and len(result.scores) else 0,profile))
                        del result
                        image.close();bitmap.close()
                page.close()
    else:
        with Image.open(io.BytesIO(data)) as image:
            if image.width*image.height>18_000_000:raise ValueError('pixel_limit')
            if engine is None: engine=create_engine(identity_mode=not prefer_pdf_text)
            # Downsample JPEG during decoding and shrink before making copies.
            # Phone photos otherwise retain several full 12MP RGB buffers.
            image.draft('RGB', (960,960))
            image.thumbnail((960,960))
            upright=ImageOps.exif_transpose(image).convert('RGB')
            upright.thumbnail((960,960))
            best=None
            try:
                for angle in (0,90,180,270):
                    rotated=upright.rotate(angle,expand=True)
                    try: candidate=engine(np.array(rotated))
                    finally: rotated.close()
                    if best is None or orientation_score(candidate)>orientation_score(best):
                        from types import SimpleNamespace
                        best=SimpleNamespace(txts=candidate.txts, scores=candidate.scores, boxes=candidate.boxes)
                    del candidate
                    # Release transient ONNX/OpenCV arenas between orientations.
                    if sys.platform=='linux':
                        import gc, ctypes
                        gc.collect()
                        try: ctypes.CDLL(None).malloc_trim(0)
                        except AttributeError: pass
                texts.append(layout_text(best))
                scores.extend(float(s) for s in (best.scores if best.scores is not None else []))
            finally: upright.close()
    if return_text:
        return '\n'.join(texts), scores
    main=evaluate_text('\n'.join(texts),sum(scores)/len(scores) if scores else 0,profile)
    for candidate in alternatives:
        if all(candidate.get(k) for k in ('legible','identity','name_matches','number_matches','birth_matches','expiry_read_and_valid')) and not main.get('fictitious'):
            return candidate
    return main

def company_evidence(text, confidence, profile, company):
    from admission_company_evidence import evaluate_company
    return evaluate_company(text, confidence, profile, company)


if __name__=='__main__':
    payload=json.loads(sys.stdin.buffer.read(30*1024*1024))
    documents=payload['documents']
    if not 1 <= len(documents) <= 2:raise ValueError('document_count_limit')
    engine=None if payload.get('company') else create_engine();texts=[];scores=[];source_scores=[];total=0
    for encoded in documents:
        raw=base64.b64decode(encoded,validate=True);total+=len(raw)
        if total>20*1024*1024:raise ValueError('byte_limit')
        text,confidence=read_bytes(raw,payload['profile'],engine,True,bool(payload.get('company')))
        texts.append(text);scores.extend(confidence);source_scores.append(confidence)
    # Front and reverse form one identity. Raw OCR never leaves this subprocess.
    text='\n'.join(texts);confidence=sum(scores)/len(scores) if scores else 0
    result=(company_evidence(text,confidence,payload['profile'],payload['company']) if payload.get('company')
        else evaluate_text(text,confidence,payload['profile']))
    if payload.get('classify') and len(documents) == 1:
        from admission_secretariat import classify
        result['content_kind'] = classify(text, result)
    if payload.get('classify'):
        from admission_secretariat import classify
        readings = [result] if len(documents) == 1 else [
            evaluate_text(item, sum(values)/len(values) if values else 0, payload['profile'])
            for item, values in zip(texts, source_scores)]
        result['content_kinds'] = [classify(item, reading) for item, reading in zip(texts, readings)]
        if len(readings) == 2 and not payload.get('company'):
            front, reverse = readings
            number = norm(payload['profile'].get('tax_id', ''))
            mrz_ids = mrz_personal_numbers(texts[1])
            result['separate_identity_matches'] = bool(
                front.get('number_matches') and front.get('name_matches') and reverse.get('name_matches')
                and mrz_ids == {number} and not any(reading.get('fictitious') for reading in readings))
    print(json.dumps(result))

