"""Read scanned pages in bounded overlapping regions, without network access."""
import re
import unicodedata


def compact(text):
    value = unicodedata.normalize('NFKD', text.upper())
    return re.sub('[^A-Z0-9]', '', value)


def join_fragments(left, right):
    """Remove only exact overlap between independently read fragments."""
    if compact(right) == compact(left):
        return left
    a, b = left.split(), right.split()
    for count in range(min(len(a), len(b)), 0, -1):
        if [compact(t) for t in a[-count:]] == [compact(t) for t in b[:count]]:
            return ' '.join(a + b[count:])
    return left + ' ' + right


def merge_lines(records):
    rows = []
    for record in sorted(records, key=lambda r: (r['y'], r['x'])):
        target = next((row for row in reversed(rows[-4:])
            if abs(row[0]['y']-record['y']) <= min(row[0]['height'], record['height'])*.7), None)
        if target is None:
            rows.append([record])
        else:
            target.append(record)
    texts, scores = [], []
    for row in rows:
        selected = []
        for record in sorted(row, key=lambda r: (-min(r.get('margin', r['height']*2), r['height']*2), -r['score'])):
            if any(min(record['x']+record['width'], other['x']+other['width'])-max(record['x'], other['x'])
                   > min(record['width'], other['width'])*.7 for other in selected):
                continue
            selected.append(record)
        line = ''
        for record in sorted(selected, key=lambda r: r['x']):
            if record.get('word'):
                line = (line+' '+record['text']).strip()
            else:
                line = join_fragments(line, record['text']) if line else record['text']
        texts.append(line)
        scores.append(sum(r.get('line_score', r['score']) for r in selected)/len(selected))
    return '\n'.join(texts), scores


def read_scanned_page(page, scan, release=None):
    width, height = page.get_size()
    bitmap = page.render(scale=min(2, 1800/max(width, height)), limit_image_cache=True)
    try:image = bitmap.to_pil().copy()
    finally:bitmap.close()
    if release:
        release()
        import gc, sys
        gc.collect()
        if sys.platform == 'linux':
            import ctypes
            try:ctypes.CDLL(None).malloc_trim(0)
            except AttributeError:pass
    records = []
    try:
        w, h = image.size
        for top in (0, .3, .6):
            for left in (0, .35):
                x, y = int(w*left), int(h*top)
                crop = image.crop((x, y, min(w, int(w*(left+.65))), min(h, int(h*(top+.4)))))
                original_width = crop.width
                original_height = crop.height
                try:
                    result = scan(crop)
                    factor = original_width/crop.width
                    if result.txts is None:
                        continue
                    words = getattr(result, 'word_results', None) or ()
                    items = []
                    for index, (text, box, score) in enumerate(zip(result.txts, result.boxes, result.scores)):
                        line = words[index] if index < len(words) else None
                        if line and all(isinstance(item, (tuple, list)) and len(item) == 3 and item[2] is not None for item in line):
                            items.extend((text, confidence, box, float(score), True) for text, confidence, box in line)
                        else:
                            items.append((text, score, box, float(score), False))
                    for text, score, box, line_score, word in items:
                        xs, ys = [float(p[0])*factor+x for p in box], [float(p[1])*factor+y for p in box]
                        if max(xs)-min(xs) < 1 or max(ys)-min(ys) < 1:
                            continue
                        records.append({'text': text, 'score': float(score), 'line_score': line_score, 'word': word, 'x': min(xs),
                            'y': sum(ys)/len(ys), 'height': max(ys)-min(ys), 'width': max(xs)-min(xs),
                            'margin': max(0, min(min(xs)-x, x+original_width-max(xs), min(ys)-y, y+original_height-max(ys)))})
                finally:
                    crop.close()
        return merge_lines(records)
    finally:
        image.close()
