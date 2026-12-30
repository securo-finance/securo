"""A national NFS-e with every field its printed version may show, on the official schema."""
from __future__ import annotations

from typing import Any

from lxml import etree

from app.fiscal_documents.nfse_nacional.dps import NAMESPACE, VERSION
from app.fiscal_documents.nfse_nacional.schemas import check_schema
from app.fiscal_documents.nfse_nacional.signature import sign
from tests.fiscal_certificates import CNPJ, OTHER_CNPJ, PASSWORD, make_pfx

KEY = "35503082211222333000181000000000014226120090000420"[:49] + "7"
REPLACED_KEY = "3" * 50
SERVICE = "Desenvolvimento de sistema de gestão: análise, programação e testes"

Tree = dict[str, Any]


def _address(city: str = "3550308", postal_code: str = "01310100") -> Tree:
    return {
        "endNac": {"cMun": city, "CEP": postal_code},
        "xLgr": "Avenida Paulista", "nro": "1000", "xCpl": "Sala 12", "xBairro": "Bela Vista",
    }  # fmt: skip


def note(environment: str = "1", key: str = KEY) -> Tree:
    """What a note may say, as nested dicts in the schema's order. Change it, then `xml` it."""
    return {
        "xLocEmi": "São Paulo", "xLocPrestacao": "São José dos Campos", "nNFSe": "14",
        "cLocIncid": "3549904", "xLocIncid": "São José dos Campos",
        "xTribNac": "Análise e desenvolvimento de sistemas.",
        "xTribMun": "Análise de sistemas (código do município)",
        "verAplic": "SIMULATOR", "ambGer": "2", "tpEmis": "1", "cStat": "100",
        "dhProc": "2026-12-27T14:05:09-03:00", "nDFSe": "77",
        "emit": {
            "CNPJ": CNPJ, "IM": "12345", "xNome": "STUDIO AURORA LTDA",
            "enderNac": {
                "xLgr": "Rua Augusta", "nro": "100", "xBairro": "Consolação",
                "cMun": "3550308", "UF": "SP", "CEP": "01304000",
            },
            "fone": "1133334444", "email": "oi@example.com",
        },
        "valores": {
            "vCalcAjusteBCISSQN": "11.00", "tpBM": "3", "vCalcBM": "12.00", "vBC": "12345.67",
            "pAliqAplic": "2.50", "vISSQN": "308.64", "vTotalRet": "185.19", "vLiq": "12100.48",
        },
        "xOutInf": "Aviso da prefeitura",
        "IBSCBS": {
            "cLocalidadeIncid": "3304557", "xLocalidadeIncid": "Rio de Janeiro",
            "valores": {
                "vBC": "12000.01", "vCalcAjusteBCIBSCBS": "13.00",
                "uf": {"pIBSUF": "0.10", "pRedAliqUF": "60.00", "pAliqEfetUF": "0.04"},
                "mun": {"pIBSMun": "0.05", "pRedAliqMun": "61.00", "pAliqEfetMun": "0.02"},
                "fed": {"pCBS": "0.90", "pRedAliqCBS": "62.00", "pAliqEfetCBS": "0.36"},
            },
            "totCIBS": {
                "vTotNF": "12151.24",
                "gIBS": {
                    "vIBSTot": "7.20",
                    "gIBSUFTot": {"vIBSUF": "4.80"},
                    "gIBSMunTot": {"vIBSMun": "2.40"},
                },
                "gCBS": {"vCBS": "43.20"},
            },
        },
        "DPS": {"infDPS": {
            "tpAmb": environment, "dhEmi": "2026-12-27T14:04:58-03:00", "verAplic": "SECURO",
            "serie": "900", "nDPS": "42", "dCompet": "2026-12-20", "tpEmit": "1",
            "finNFSe": "0", "cLocEmi": "3550308",
            "subst": {"chSubstda": REPLACED_KEY, "cMotivo": "05"},
            "prest": {
                "CNPJ": CNPJ, "IM": "12345", "fone": "1133334444", "email": "oi@example.com",
                "regTrib": {"opSimpNac": "3", "regApTribSN": "1", "regEspTrib": "6"},
            },
            "toma": {
                "CNPJ": OTHER_CNPJ, "IM": "998877", "xNome": "Padaria São João",
                "end": _address(), "fone": "1155556666", "email": "ana@example.com",
            },
            "indDest": "1",
            "dest": {
                "CPF": "52998224725", "xNome": "Ana Conceição Muñoz",
                "end": _address("2304400", "60125151"), "fone": "85977778888",
                "email": "dest@example.com",
            },
            "interm": {
                "NIF": "XY-123456", "xNome": "Broker Größe GmbH",
                "end": {
                    "endExt": {
                        "cPais": "DE", "cEndPost": "10115", "xCidade": "Berlin",
                        "xEstProvReg": "BE",
                    },
                    "xLgr": "Invalidenstraße", "nro": "7", "xBairro": "Mitte",
                },
                "email": "broker@example.com",
            },
            "serv": {
                "locPrest": {"cLocPrestacao": "3549904"},
                "cServ": {
                    "cTribNac": "010701", "cTribMun": "001", "cNBS": "115023000",
                    "xDescServ": SERVICE,
                },
                "obra": {"cObra": "OBRA-9"},
                "infoCompl": {
                    "idDocTec": "ART-5", "docRef": "Contrato 8/2026", "xPed": "PED-3",
                    "gItemPed": {"xItemPed": "4"}, "xInfComp": "Pagamento em 30 dias",
                },
            },
            "valores": {
                "vServPrest": {"vServ": "12500.00"},
                "vDescCondIncond": {"vDescIncond": "100.00", "vDescCond": "50.00"},
                "vAjusteBC": {"vAjusteBCISSQN": "20.00"},
                "trib": {
                    "tribMun": {
                        "tribISSQN": "1",
                        "exigSusp": {
                            "tpSusp": "1", "nProcesso": "000000000000000000000000000123",
                        },
                        "tpRetISSQN": "1",
                    },
                    "tribFed": {
                        "piscofins": {
                            "CST": "01", "vBCPisCofins": "12345.67", "pAliqPis": "0.65",
                            "pAliqCofins": "3.00", "vPis": "80.25", "vCofins": "370.37",
                            "tpRetPisCofins": "8",
                        },
                        "vRetCP": "61.00", "vRetIRRF": "62.00", "vRetCSLL": "62.19",
                    },
                    "totTrib": {"vTotTrib": {
                        "vTotTribFed": "1681.25", "vTotTribEst": "0.00", "vTotTribMun": "308.64",
                    }},
                },
            },
            "IBSCBS": {
                "indFinal": "0", "cIndOp": "100301",
                "valores": {"trib": {"CST": "000", "cClassTrib": "000001"}},
            },
        }},
    }  # fmt: skip


def _fill(parent: etree._Element, tree: Tree) -> None:
    for name, value in tree.items():
        child = etree.SubElement(parent, f"{{{NAMESPACE}}}{name}")
        if isinstance(value, dict):
            _fill(child, value)
        else:
            child.text = value
        if name == "DPS":
            child.set("versao", VERSION)
        if name == "infDPS":
            child.set("Id", "DPS" + "3550308" + "2" + CNPJ + "00900" + "42".zfill(15))


def xml(tree: Tree, key: str = KEY, *, checked: bool = True) -> bytes:
    """Signed, and held against the schema so no test prints what Sefin can't make."""
    from app.fiscal_documents.nfse_nacional.certificate import open_company_certificate

    nsmap: Any = {None: NAMESPACE}
    root = etree.Element(f"{{{NAMESPACE}}}NFSe", nsmap=nsmap, versao=VERSION)
    info = etree.SubElement(root, f"{{{NAMESPACE}}}infNFSe", Id=f"NFS{key}")
    _fill(info, tree)
    document = sign(root, open_company_certificate(make_pfx(), PASSWORD, CNPJ)[0])
    if checked:
        check_schema(document, "NFSe")
    return document
