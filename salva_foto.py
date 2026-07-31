# -*- coding: utf-8 -*-
"""
Sincroniza as fotos dos produtos: busca no Supabase os produtos que ainda estao
sem foto no dash, extrai a imagem do ERP Capta, sobe para o servidor (FTP) na
pasta wp-content/uploads/fotos e limpa os arquivos locais no final.

Fluxo:
    1. Consulta o Supabase os produtos com:
         tem_imagem_dash = false  (ainda nao tem foto publicada)
         ignorar_imagem  = false  (nao foi marcado para ignorar)
         tem_imagem_capta = true  (em tese existe imagem no Capta)
    2. Para cada SKU, busca a imagem (figjpgs) no Capta e salva na pasta local.
    3. Os SKUs que NAO tem imagem no Capta -> marca tem_imagem_capta = false
       no Supabase (assim nao sao mais tentados nas proximas rodadas).
    4. Sobe as fotos encontradas para o FTP (pasta fotos) como <SKU>.JPG.
    5. Apaga os arquivos locais que foram enviados.

Uso:
    python salva_foto.py            -> processa a fila normal (query do Supabase)
    python salva_foto.py CL04835    -> processa apenas 1 SKU (para teste)

A pasta local de fotos e criada automaticamente se nao existir.
"""

import ftplib
import os
import sys

import psycopg2
import pymssql
from dotenv import load_dotenv

load_dotenv()

# ------------------------------------------------------------
# Configuracoes (todas via .env)
# ------------------------------------------------------------
# Capta (SQL Server)
CAPTA_SERVER = os.getenv('CAPTA_DB_SERVER')
CAPTA_DB = os.getenv('CAPTA_DB_DATABASE')
CAPTA_USER = os.getenv('CAPTA_DB_USERNAME')
CAPTA_PASS = os.getenv('CAPTA_DB_PASSWORD')

# Supabase (Postgres) - string de conexao completa
SUPABASE_URL = os.getenv('SUPABASE_DB_URL')

# FTP das fotos.
# A conta 'datasets@' e chrootada na pasta datasets/ e NAO alcanca a pasta
# fotos/. Por isso as fotos usam uma conta FTP propria (FTP_FOTOS_*), cuja raiz
# deve dar acesso a pasta de fotos. Se as FTP_FOTOS_* nao forem preenchidas,
# cai de volta nas credenciais principais (FTP_*).
FTP_HOST = os.getenv('FTP_FOTOS_HOST') or os.getenv('FTP_HOST')
FTP_USER = os.getenv('FTP_FOTOS_USERNAME') or os.getenv('FTP_USERNAME')
FTP_PASS = os.getenv('FTP_FOTOS_PASSWORD') or os.getenv('FTP_PASSWORD')
# Pasta de destino das fotos, relativa a raiz da conta FTP acima.
# - se a conta ja nasce dentro de fotos/  -> use '.'
# - se a conta nasce em uploads/          -> use 'fotos'
FTP_FOTOS_DIR = os.getenv('FTP_FOTOS_DIR', 'fotos')

# Pasta local temporaria onde as fotos sao salvas antes do upload
LOCAL_FOTOS_DIR = os.getenv('LOCAL_FOTOS_DIR', 'fotos_temp')


# ------------------------------------------------------------
# Conexoes
# ------------------------------------------------------------
def conn_capta():
    try:
        return pymssql.connect(CAPTA_SERVER, CAPTA_USER, CAPTA_PASS, CAPTA_DB,
                               login_timeout=15)
    except Exception as e:
        print(f'ERRO ao conectar no Capta ({CAPTA_SERVER}): {e}')
        raise


def conn_supabase():
    if not SUPABASE_URL:
        raise SystemExit('ERRO: SUPABASE_DB_URL nao definida no .env.')
    try:
        return psycopg2.connect(SUPABASE_URL, connect_timeout=15)
    except Exception as e:
        print(f'ERRO ao conectar no Supabase: {e}')
        print('Verifique a SUPABASE_DB_URL no .env (senha, host, IPv4/pooler).')
        raise


# A coluna figjpgs e do tipo TEXT (legado); a conversao em dois passos
# (TEXT -> VARCHAR -> VARBINARY) garante os bytes crus do JPEG.
SQL_FOTO_CAPTA = """
SELECT CAST(CAST(figjpgs AS VARCHAR(MAX)) AS VARBINARY(MAX)) AS foto
FROM sljpro WITH(NOLOCK)
WHERE RTRIM(cpros) = %s
"""


# ------------------------------------------------------------
# Passos
# ------------------------------------------------------------
def buscar_fila(sku_unico=None):
    """Retorna a lista de SKUs a processar."""
    if sku_unico:
        return [sku_unico.strip().upper()]

    conn = conn_supabase()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT cod_prod
            FROM public.produtos
            WHERE tem_imagem_dash = false
              AND ignorar_imagem = false
              AND tem_imagem_capta = true
            ORDER BY cod_prod
        """)
        skus = [r[0].strip().upper() for r in cur.fetchall()]
    finally:
        conn.close()
    return skus


def baixar_fotos(skus, pasta):
    """Baixa do Capta. Retorna (encontradas, sem_imagem)."""
    encontradas, sem_imagem = [], []

    conn = conn_capta()
    try:
        cur = conn.cursor()
        for sku in skus:
            cur.execute(SQL_FOTO_CAPTA, (sku,))
            linha = cur.fetchone()
            foto = linha[0] if linha else None

            if not foto:
                print(f'[SEM IMAGEM NO CAPTA] {sku}')
                sem_imagem.append(sku)
                continue

            caminho = os.path.join(pasta, f'{sku}.JPG')
            with open(caminho, 'wb') as f:
                f.write(foto)
            print(f'[BAIXADA] {sku}.JPG ({len(foto)} bytes)')
            encontradas.append(sku)
    finally:
        conn.close()

    return encontradas, sem_imagem


def marcar_sem_imagem(skus):
    """Marca tem_imagem_capta = false para os SKUs sem imagem no Capta."""
    if not skus:
        return
    conn = conn_supabase()
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE public.produtos
            SET tem_imagem_capta = false
            WHERE cod_prod = ANY(%s)
        """, (skus,))
        conn.commit()
        print(f'{cur.rowcount} produto(s) marcados como tem_imagem_capta=false.')
    finally:
        conn.close()


def enviar_e_limpar(skus, pasta):
    """Sobe cada foto para o FTP e apaga o arquivo local em seguida.
    Retorna a lista de SKUs enviados com sucesso."""
    if not skus:
        return []

    ftp = ftplib.FTP(FTP_HOST, FTP_USER, FTP_PASS)
    ftp.encoding = 'utf-8'
    if FTP_FOTOS_DIR and FTP_FOTOS_DIR != '.':
        ftp.cwd(FTP_FOTOS_DIR)  # entra na pasta de fotos

    enviadas = []
    try:
        for sku in skus:
            caminho = os.path.join(pasta, f'{sku}.JPG')
            if not os.path.exists(caminho):
                continue
            with open(caminho, 'rb') as f:
                ftp.storbinary(f'STOR {sku}.JPG', f)
            os.remove(caminho)  # apaga local apos enviar
            enviadas.append(sku)
            print(f'[ENVIADA + LIMPA] {sku}.JPG')
    finally:
        ftp.quit()

    return enviadas


def marcar_com_imagem_dash(skus):
    """Marca tem_imagem_dash = true para as fotos que subiram ao servidor."""
    if not skus:
        return
    conn = conn_supabase()
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE public.produtos
            SET tem_imagem_dash = true
            WHERE cod_prod = ANY(%s)
        """, (skus,))
        conn.commit()
        print(f'{cur.rowcount} produto(s) marcados como tem_imagem_dash=true.')
    finally:
        conn.close()


def main():
    sku_unico = sys.argv[1] if len(sys.argv) > 1 else None

    # cria a pasta local se nao existir (roda so na primeira vez)
    os.makedirs(LOCAL_FOTOS_DIR, exist_ok=True)

    print('=' * 55)
    print('SINCRONIZACAO DE FOTOS - Capta -> FTP')
    print('=' * 55)

    try:
        skus = buscar_fila(sku_unico)
    except Exception:
        print('Abortado: nao foi possivel obter a fila do Supabase.')
        sys.exit(1)
    print(f'{len(skus)} produto(s) na fila.\n')
    if not skus:
        print('Nada a fazer.')
        return

    encontradas, sem_imagem = baixar_fotos(skus, LOCAL_FOTOS_DIR)

    print('-' * 55)
    marcar_sem_imagem(sem_imagem)

    print('-' * 55)
    enviadas = enviar_e_limpar(encontradas, LOCAL_FOTOS_DIR)

    print('-' * 55)
    marcar_com_imagem_dash(enviadas)

    print('=' * 55)
    print(f'Fila: {len(skus)} | Baixadas do Capta: {len(encontradas)} | '
          f'Enviadas ao FTP: {len(enviadas)} | Sem imagem no Capta: {len(sem_imagem)}')
    print('=' * 55)


if __name__ == '__main__':
    main()
