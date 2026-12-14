"""Códigos de modalidade DICOM (0008,0060) aceitos no cadastro de modalidades.

Termos definidos do DICOM PS3.3 C.7.3.1.1.1 (sem os aposentados). A lista é a fonte única:
a UI monta o select a partir de GET /api/dicom/modality-codes.
"""

from __future__ import annotations

MODALITY_CODES: dict[str, str] = {
    "CR": "Radiografia computadorizada",
    "DX": "Radiografia digital",
    "CT": "Tomografia computadorizada",
    "MR": "Ressonância magnética",
    "US": "Ultrassom",
    "MG": "Mamografia",
    "XA": "Angiografia por raios X",
    "RF": "Radiofluoroscopia",
    "NM": "Medicina nuclear",
    "PT": "PET",
    "BMD": "Densitometria óssea",
    "IO": "Radiografia intraoral",
    "PX": "Radiografia panorâmica",
    "RG": "Radiografia (filme digitalizado)",
    "ES": "Endoscopia",
    "XC": "Fotografia externa",
    "GM": "Microscopia geral",
    "SM": "Microscopia de lâmina",
    "OP": "Fotografia oftálmica",
    "OPT": "Tomografia oftálmica (OCT)",
    "OPV": "Campo visual",
    "OPM": "Mapeamento oftálmico",
    "OAM": "Medidas axiais oftálmicas",
    "IVOCT": "OCT intravascular",
    "IVUS": "Ultrassom intravascular",
    "OCT": "Tomografia de coerência óptica",
    "ECG": "Eletrocardiograma",
    "EEG": "Eletroencefalograma",
    "EMG": "Eletromiograma",
    "EOG": "Eletro-oculograma",
    "EPS": "Eletrofisiologia cardíaca",
    "HD": "Forma de onda hemodinâmica",
    "RESP": "Forma de onda respiratória",
    "AU": "Áudio",
    "DOC": "Documento",
    "SR": "Relatório estruturado (SR)",
    "KO": "Seleção de imagens (KO)",
    "PR": "Estado de apresentação (PR)",
    "SEG": "Segmentação",
    "REG": "Registro (REG)",
    "OT": "Outra",
    "AR": "Autorrefração",
    "ASMT": "Avaliação de conteúdo",
    "BDUS": "Ultrassom de densitometria",
    "BI": "Imagem biomagnética",
    "CFM": "Mapa de fluxo de consistência",
    "CTPROTOCOL": "Protocolo de TC",
    "DMS": "Dermoscopia",
    "DG": "Diafanografia",
    "FID": "Fiduciais",
    "HC": "Câmera híbrida",
    "IOL": "Cálculo de lente intraocular",
    "KER": "Ceratometria",
    "LEN": "Lensometria",
    "LS": "Scanner a laser",
    "M3D": "Modelo para manufatura 3D",
    "OPTBSV": "OCT B-scan volumétrico",
    "OPTENF": "OCT en face",
    "OSS": "Sistema de rastreamento óptico",
    "PA": "Fotoacústica",
    "PLAN": "Plano",
    "POS": "Posição",
    "RTDOSE": "Radioterapia: dose",
    "RTIMAGE": "Radioterapia: imagem",
    "RTINTENT": "Radioterapia: intenção",
    "RTPLAN": "Radioterapia: plano",
    "RTRAD": "Radioterapia: radiação",
    "RTRECORD": "Radioterapia: registro de tratamento",
    "RTSEGANN": "Radioterapia: anotação de segmentação",
    "RTSTRUCT": "Radioterapia: estrutura",
    "RWV": "Mapa de valores reais",
    "SMR": "Relatório estereométrico",
    "SRF": "Refração subjetiva",
    "STAIN": "Coloração automatizada",
    "TEXTUREMAP": "Mapa de textura",
    "TG": "Termografia",
    "VA": "Acuidade visual",
    "XAPROTOCOL": "Protocolo de XA",
}


def normalize_modality(value: str | None) -> str | None:
    """Maiúsculas, sem espaços; vazio vira None. Não valida contra a lista (registros antigos)."""
    text = str(value or "").strip().upper()
    return text or None


def is_known_modality(value: str | None) -> bool:
    return value is None or value in MODALITY_CODES
