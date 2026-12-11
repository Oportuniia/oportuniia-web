"""Company-document consistency checks, not authenticity or current registry status."""
import re
import unicodedata


def normalized(text):
    return ' '.join(unicodedata.normalize('NFKD', text.upper()).encode('ascii', 'ignore').decode().split())


def compact(text):
    return re.sub('[^A-Z0-9]', '', normalized(text))


ROLE = r'(?:ADMINISTRADOR(?:A)? (?:UNIC[OA]|SOLIDARI[OA]|MANCOMUNAD[OA])|APODERAD[OA])'
IDENTITY = r'(?:[0-9][ \t]*){8}[A-Z]|[XYZ][ \t]*(?:[0-9][ \t]*){7}[A-Z]'
PREFACE = r'(?:(?:DE LA REFERIDA SOCIEDAD A|DE LA SOCIEDAD A|DE LA MISMA A|D\./DA\.|D\.|DON|DONA|A)\s+)*'
SOLIDARY_APPOINTMENT = re.compile(
    r'\bSE NOMBRA(?:N)? (?:POR PLAZO INDEFINIDO )?COMO ADMINISTRADORES SOLIDARIOS? '
    r'DE LA SOCIEDAD (A (?:DONA|DON) [A-Z ,\-]{3,1500}?)(?= CUYOS DATOS|[.;])'
    r'[^.]{0,250}\.\s*(?:LOS ADMINISTRADORES DESIGNADOS ACEPTARON EL CARGO)\b'
)
APPOINTED_PERSON = re.compile(r'\bA (?:DONA|DON) ([A-Z -]+?)(?=\s*,|\s+Y A (?:DONA|DON)\b|$)')


def person_tokens(text):
    text = text.strip(' ,:;')
    text = re.sub(r'^(?:(?:DE LA REFERIDA SOCIEDAD A|DE LA SOCIEDAD A|DE LA MISMA A|A|DON|DONA) )+', '', text)
    if not re.fullmatch(r'[A-Z]+(?:[ ,]+[A-Z]+)*', text):
        return []
    return sorted(re.findall('[A-Z]+', text))


def appointments(text, profile):
    expected = sorted(re.findall('[A-Z]+', normalized(profile['full_name'])))
    identity = compact(profile['tax_id'])
    roles = []
    text = re.sub(r'\bADM\.NISTRADOR\b', 'ADMINISTRADOR', text)
    # A surname-first registry entry is equivalent only if every name token
    # and the identity number match exactly inside the appointment statement.
    for match in re.finditer('('+ROLE+r')[ ,:]+'+PREFACE+r'(.{0,200}?)\s+CON\s+(?:DNI|NIF)(?:\s+NUMERO)?[ :.-]*('+IDENTITY+')', text):
        if person_tokens(match[2]) == expected and compact(match[3]) == identity:
            roles.append(match[1])
    # Direct declarations also occur as "Administradora unica Nombre Apellidos."
    # Do not accept a nearby witness name or an unqualified administrator role.
    if identity in compact(text):
        for match in re.finditer('('+ROLE+r')[ ,:]+'+PREFACE+r'([A-Z][A-Z ,]{2,150}?)(?=,\s*QUIEN ACEPTA|[.;]|$)', text):
            if person_tokens(match[2]) == expected:
                roles.append(match[1])
    for match in re.finditer(r'(?:^|[.;])\s*([A-Z][A-Z ,]{2,150}?),?\s+(?:DNI|NIF)[ :.-]*('
                             + IDENTITY + r')\s*,\s*(' + ROLE + ')', text):
        if person_tokens(match[1]) == expected and compact(match[2]) == identity:
            roles.append(match[3])
    return roles


def accepted_solidary_appointment(pages, profile, company):
    expected = person_tokens(normalized(profile['full_name']))
    name = re.escape(normalized(profile['full_name']))
    identity = compact(profile['tax_id'])
    identification = re.compile(
        r'\b(?:DON|DONA) ' + name
        + r'\b(?:(?!\b(?:DON|DONA)\b)[^.;]){0,240}\b(?:DNI|NIF)(?: NUMERO)?[ :.-]*(' + IDENTITY + r')\b'
    )
    if not any(compact(match[1]) == identity for page in pages for match in identification.finditer(page)):
        return False
    represented_company = re.compile(
        r'\bADMINISTRADORES SOLIDARIOS ENTRANTES DE LA ENTIDAD MERCANTIL\s+["“]?'
        + r'[ .]*'.join(map(re.escape, compact(company['name']))) + r'\b'
    )
    for page in pages:
        for match in SOLIDARY_APPOINTMENT.finditer(page):
            names = APPOINTED_PERSON.findall(match[1])
            if expected not in [person_tokens(person.replace('-', ' ')) for person in names]:
                continue
            for other_page in pages:
                for company_match in represented_company.finditer(other_page):
                    appearance = compact(other_page[max(0, company_match.start() - 1700):company_match.start()])
                    if all(compact(person) in appearance for person in names):
                        return True
    return False


def evaluate_company(text, confidence, profile, company):
    pages = [normalized(page) for page in text.split('\f')]
    upper = ' '.join(pages)
    company_matches = bool(company['name'] and company['tax_id'] and
        compact(company['name']) in compact(text) and compact(company['tax_id']) in compact(text))
    roles = [role for page in pages for role in appointments(page, profile)]
    if company_matches and accepted_solidary_appointment(pages, profile, company):
        roles = [role for role in roles if 'SOLIDARI' not in role] + ['ADMINISTRADOR SOLIDARIO']
    joint = any('MANCOMUNAD' in role for role in roles)
    revoked_or_sample = bool(re.search(r'REVOCAD|SIN EFECTO|FICTICIO|SPECIMEN|SIN VALIDEZ|\bSAMPLE\b', upper))
    # Statutes enumerate possible management structures. Only an appointment
    # of this person creates a joint-signature conflict; the list alone does not.
    ambiguous = joint or revoked_or_sample or len(set(roles)) > 1
    constitution = company_matches and any(re.search(r'ESCRITURA.{0,80}CONSTITUCION|CONSTITUCION.{0,80}SOCIEDAD', page)
        or (re.search(r'(?:SE CONSTITUYO|FUE CONSTITUIDA|CONSTITUIDA).{0,60}ESCRITURA', page)
            and re.search(r'NOTARIO|PROTOCOLO|INSCRIPCION', page)) for page in pages
            if compact(company['name']) in compact(page))
    return {'legible': len(compact(text)) > 100 and confidence >= .8,
        'company_matches': company_matches,
        'fiscal': bool(re.search(r'IDENTIFICACION FISCAL|NIF (?:DEFINITIVO|PROVISIONAL)|AGENCIA TRIBUTARIA', upper)),
        'constitution': bool(constitution),
        'representation': bool(roles) and not ambiguous,
        'ambiguous': ambiguous}
