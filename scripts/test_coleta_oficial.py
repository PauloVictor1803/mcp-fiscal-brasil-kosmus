"""Verifica que falhas parciais não escondem o resultado das demais fontes."""
import contextlib
from datetime import date
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import requests
import atualizar_tabelas_oficiais as coletor

def response(url, status=200):
    r=requests.Response();r.status_code=status;r.url=url
    r._content=(b'%PDF'+b'a'*21000) if url.endswith('.pdf') else (b'<html>'+b'a'*21000)
    return r

class ColetaTest(unittest.TestCase):
    def test_modo_sem_cache_preserva_origem_e_hash(self):
        import hashlib
        def get(url,**kwargs):
            self.assertEqual(kwargs['params']['nocache'],'1')
            name=kwargs['params']['fonte']
            filename=next(k for k,v in coletor.RELAY_NAMES.items() if v==name)
            r=response(coletor.URLS[filename]);r.headers.update({'X-Official-Source':coletor.URLS[filename],'X-Source-SHA256':hashlib.sha256(r.content).hexdigest(),'X-Worker-Cache':'BYPASS','X-Source-Diagnostics':'{"sem_cache":true,"origem_cf_cache":"DYNAMIC"}'})
            return r
        with tempfile.TemporaryDirectory(dir=coletor.ROOT) as tmp,patch.object(coletor.requests,'get',side_effect=get),contextlib.redirect_stdout(io.StringIO()):
            coletor.download(Path(tmp),True,True)
            self.assertEqual(len(list(Path(tmp).iterdir())),4)

    def test_telemetria_cache_e_erro_sem_inferir_origem(self):
        r=response('https://teste')
        r.headers.update({'X-Worker-Cache':'HIT','X-Fetched-At':'2026-10-23T10:00:00Z','X-Source-Diagnostics':'{"origem_http":null,"coleta_anterior":{"origem_http":200}}'})
        meta=coletor.telemetry(r)
        self.assertEqual(meta['worker_cache'],'HIT');self.assertIsNone(meta['diagnostico']['origem_http'])
        r=response('https://teste',502);r._content=b'{"origem_http":522,"origem_bytes":16}'
        self.assertEqual(coletor.telemetry(r)['diagnostico']['origem_http'],522)
        r._content=b'nao e JSON'
        self.assertEqual(coletor.telemetry(r)['diagnostico'],{})

    def test_falha_permanente_nao_esconde_demais_fontes(self):
        calls=[]
        def get(url,**kwargs):
            calls.append(url)
            return response(url,403 if 'CV142_18' in url else 200)
        log=io.StringIO()
        with tempfile.TemporaryDirectory(dir=coletor.ROOT) as tmp,patch.object(coletor.requests,'get',side_effect=get),contextlib.redirect_stdout(log):
            with self.assertRaisesRegex(RuntimeError,'cest.html'):
                coletor.download(Path(tmp))
            self.assertEqual(len(list(Path(tmp).iterdir())),3)
        self.assertEqual(len(calls),4)
        self.assertIn('RESUMO_COLETA',log.getvalue())
        for name in coletor.URLS:self.assertIn(name,log.getvalue())

    def test_falha_transitoria_tem_backoff_e_recupera(self):
        attempts={}
        def get(url,**kwargs):
            attempts[url]=attempts.get(url,0)+1
            return response(url,502 if attempts[url]==1 else 200)
        with tempfile.TemporaryDirectory(dir=coletor.ROOT) as tmp,patch.object(coletor.requests,'get',side_effect=get),patch.object(coletor.time,'sleep') as sleep,contextlib.redirect_stdout(io.StringIO()):
            coletor.download(Path(tmp))
            self.assertEqual(len(list(Path(tmp).iterdir())),4)
            self.assertEqual(sleep.call_count,4)
        self.assertTrue(all(v==2 for v in attempts.values()))

def linha(cest, ncm, descricao):
    return f'<tr><td>1.0</td><td>{cest}</td><td>{ncm}</td><td>{descricao}</td></tr>'

def pagina_cest(redacoes_xiv, pular=(), titulo='<p>ANEXO {}</p>', antes_xx='', antes_i=''):
    """Página mínima com os anexos I a XXVI, o XXVII e as redações do Anexo XIV."""
    html = ['<p>Nova redação dada à cláusula sexta, efeitos a partir de 01.01.20.</p>']
    fixas = {'II': linha('01.007.00', '4823.90.9', 'Juntas, gaxetas') + linha('01.110.00', '', 'Revogado')
                 + linha('01.042.00', '8421.32.00', 'Depuradores'),
             'XX': linha('21.001.00', '7321', 'Fogões'),
             'IV': linha('03.022.00', '2202.91.00', 'Cerveja sem álcool em garrafa de vidro retornável')}
    for annex in coletor.ANEXOS_CEST:
        if annex in pular: continue
        if annex == 'XIV':
            for nota, linhas in redacoes_xiv:
                html.append(f'<p>{nota}</p><p>ANEXO XIV</p><p>MEDICAMENTOS</p><table>{linhas}</table>')
            continue
        corpo = fixas.get(annex, '')
        if annex == 'III': corpo = ''.join(linha(f'02.{i // 100:03}.{i % 100:02}', '2208', f'Bebida {i}') for i in range(1000))
        html.append({'XX': antes_xx, 'I': antes_i}.get(annex, ''))
        html.append(titulo.format(annex) + f'<p>TÍTULO</p><table>{corpo}</table>')
    html.append('<p>ANEXO XXVII</p><table>' + linha('13.099.00', '3004', 'Exemplo que não é cadastro') + '</table>')
    return coletor.BeautifulSoup(''.join(html), 'html.parser')

NOVA = ('Nova redação dada ao Anexo XIV pelo Convênio ICMS 166/26, efeitos a partir de 01.01.27.',
        linha('13.001.00', '3003 3004', 'Referência') + linha('13.020.00', '3004', 'Código novo'))
ANTIGA = ('Redação original, efeitos até 31.12.26.',
          linha('13.001.00', '3003 3004', 'Referência - positiva') + linha('13.001.01', '3003 3004', 'Referência - negativa'))

class VigenciaCestTest(unittest.TestCase):
    def test_vespera_usa_a_redacao_atual_e_anuncia_a_futura(self):
        rows = coletor.parse_cest(pagina_cest([NOVA, ANTIGA]), date(2026, 12, 31))
        self.assertEqual(rows['1300100']['descricao'], 'Referência - positiva')
        self.assertEqual(rows['1300100']['fim'], '2026-12-31')
        self.assertEqual(rows['1300101']['status'], 'ativo')
        self.assertEqual(rows['1302000'], {'status': 'vigencia_futura', 'inicio': '2027-01-01'})
        self.assertNotIn('1309900', rows)

    def test_no_dia_da_virada_usa_a_nova_e_encerra_o_que_saiu(self):
        rows = coletor.parse_cest(pagina_cest([NOVA, ANTIGA]), date(2027, 1, 1))
        self.assertEqual(rows['1300100']['descricao'], 'Referência')
        self.assertNotIn('fim', rows['1300100'])
        self.assertEqual(rows['1300100']['inicio'], '2027-01-01')
        self.assertEqual(rows['1302000']['status'], 'ativo')
        self.assertEqual(rows['1300101']['status'], 'encerrado')
        self.assertEqual(rows['1300101']['encerrado_em'], '2026-12-31')
        # O servidor trata `fim` vencido como tabela desatualizada.
        self.assertNotIn('fim', rows['1300101'])

    def test_continua_valendo_quando_o_confaz_retirar_a_redacao_antiga(self):
        rows = coletor.parse_cest(pagina_cest([NOVA]), date(2027, 2, 1))
        self.assertEqual(rows['1300100']['status'], 'ativo')
        self.assertNotIn('1300101', rows)

    def test_recusa_duas_redacoes_sem_vigencia_clara(self):
        sem_data = ('Nova redação, efeitos conforme ato específico.', NOVA[1])
        repetida = ('Redação original, efeitos até 31.12.27.', ANTIGA[1])
        duas_notas = (NOVA[0] + '</p><p>' + ANTIGA[0], NOVA[1])
        for redacoes in ([sem_data, ANTIGA], [NOVA, repetida], [ANTIGA], [duas_notas]):
            with self.assertRaises(ValueError):
                coletor.parse_cest(pagina_cest(redacoes), date(2027, 1, 1))

    def test_entre_redacoes_vencidas_vale_a_mais_recente(self):
        velha = ('Redação anterior, efeitos de 01.01.20 a 31.12.24.', linha('13.001.01', '3003', 'Texto de 2024'))
        for redacoes in ([NOVA, ANTIGA, velha], [NOVA, velha, ANTIGA]):
            rows = coletor.parse_cest(pagina_cest(redacoes), date(2027, 1, 1))
            self.assertEqual(rows['1300101']['descricao'], 'Referência - negativa')
            self.assertEqual(rows['1300101']['encerrado_em'], '2026-12-31')

    def test_item_com_vigencia_propria_dentro_da_redacao_atual(self):
        nota = '<tr><td>Acrescido o item 9.0, efeitos a partir de 01.02.27.</td></tr>'
        curta = '<tr><td>Redação anterior dada ao item 8.0, efeitos até 30.06.27.</td></tr>'
        nova = (NOVA[0], NOVA[1] + nota + linha('13.030.00', '3004', 'Futuro') + curta + linha('13.031.00', '3004', 'Curto'))
        rows = coletor.parse_cest(pagina_cest([nova, ANTIGA]), date(2027, 1, 1))
        self.assertEqual(rows['1303000'], {'status': 'vigencia_futura', 'inicio': '2027-02-01'})
        self.assertEqual((rows['1303100']['inicio'], rows['1303100']['fim']), ('2027-01-01', '2027-06-30'))

    def test_aceita_variacao_simples_no_titulo_do_anexo(self):
        for titulo in ('<p>Anexo {}</p>', '<p>ANEXO {} - PRODUTOS</p>', '<h3>ANEXO {}</h3>'):
            rows = coletor.parse_cest(pagina_cest([NOVA, ANTIGA], titulo=titulo), date(2026, 12, 31))
            self.assertEqual(rows['1300101']['status'], 'ativo')

    def test_nota_de_item_fora_da_tabela_nao_vence_o_anexo(self):
        nota = '<p>Redação anterior dada ao item 9.0 do Anexo XX, efeitos até 31.01.27.</p>'
        rows = coletor.parse_cest(pagina_cest([NOVA, ANTIGA], antes_xx=nota), date(2027, 1, 1))
        self.assertNotIn('fim', rows['2100100'])

    def test_fim_do_item_nao_e_esticado_pelo_fim_do_anexo(self):
        curta = '<tr><td>Redação anterior dada ao item 8.0, efeitos até 30.06.27.</td></tr>'
        nova = ('Nova redação, efeitos de 01.01.27 a 31.12.27.', NOVA[1] + curta + linha('13.031.00', '3004', 'Curto'))
        rows = coletor.parse_cest(pagina_cest([nova, ANTIGA]), date(2027, 1, 1))
        self.assertEqual(rows['1303100']['fim'], '2027-06-30')
        self.assertEqual(rows['1300100']['fim'], '2027-12-31')

    def test_notas_do_texto_do_convenio_nao_valem_para_o_anexo_i(self):
        # Antes do Anexo I vem o texto do convênio, com várias notas próprias.
        nota = '<p>Nova redação dada pelo Conv. ICMS 1/26, efeitos a partir de 01.02.27.</p>' * 2
        rows = coletor.parse_cest(pagina_cest([NOVA, ANTIGA], antes_i=nota), date(2027, 1, 1))
        self.assertEqual(rows['1300100']['status'], 'ativo')

    def test_nota_de_varios_itens_vale_para_todos_os_citados(self):
        # Trecho real do Anexo XVII: 49.8 e 49.9 revogados, com a redação anterior logo abaixo.
        tabela = ('<table><tr><td>Revogado os itens 49.8 a 49.9 do Anexo XVII, efeitos a partir de 01.10.20.</td></tr>'
            '<tr><td>49.8</td><td>REVOGADO</td><td></td><td></td></tr><tr><td>49.9</td><td>REVOGADO</td><td></td><td></td></tr>'
            '<tr><td>Redação anterior acrescida os itens 49.8 a 49.9 ao Anexo XVII, efeitos de 01.03.20 A 30.09.20.</td></tr>'
            '<tr><td>49.8</td><td>17.049.08</td><td>1902.1</td><td>Comum</td></tr>'
            '<tr><td>49.9</td><td>17.049.09</td><td>1902.1</td><td>Sêmola</td></tr>'
            '<tr><td>50.0</td><td>17.050.00</td><td>1905.90.10</td><td>Pães</td></tr>'
            '<tr><td>Acrescidos os itens 60.5 e 60.7 ao Anexo XVII, efeitos a partir de 01.02.27.</td></tr>'
            '<tr><td>60.5</td><td>17.060.05</td><td>1902.1</td><td>A</td></tr>'
            '<tr><td>60.7</td><td>17.060.07</td><td>1902.1</td><td>B</td></tr>'
            '<tr><td>61.0</td><td>17.061.00</td><td>1902.1</td><td>C</td></tr></table>')
        rows, future = coletor.parse_cest_table(coletor.BeautifulSoup(tabela, 'html.parser').table, date(2026, 12, 31))
        self.assertEqual({k: v['status'] for k, v in rows.items()},
            {'1704908': 'revogado', '1704909': 'revogado', '1705000': 'ativo', '1706100': 'ativo'})
        self.assertNotIn('inicio', rows['1706100'])
        self.assertEqual(set(future), {'1706005', '1706007'})

    def test_itens_citados_na_nota(self):
        nota = 'Nova redação dada aos itens 49.2 ao 49.7do Anexo XVII pelo Conv. ICMS 72/20, efeitos a partir de 01.10.20.'
        self.assertEqual([coletor.note_covers(nota, i) for i in ('49.1', '49.2', '49.5', '49.7', '49.10', '72.2')],
            [False, True, True, True, False, False])
        self.assertFalse(coletor.note_covers('Nova redação dada ao item 9.0, efeitos a partir de 01.10.20.', '10.0'))

    def test_recusa_pagina_sem_um_dos_anexos(self):
        with self.assertRaisesRegex(ValueError, 'Estrutura CEST mudou'):
            coletor.parse_cest(pagina_cest([ANTIGA], pular=('XX',)), date(2026, 12, 31))

if __name__=='__main__':unittest.main()
