"""Exceções de domínio e segurança do Geoportal do COPE (mensagens em pt-BR)."""


class ErroSegurancaGeoportal(Exception):
    """Exceção base para erros de negócio e segurança tratados pela API."""

    codigo_erro: str = "ERRO_GEOPORTAL"
    status_http: int = 500
    mensagem_padrao: str = "Erro interno ao processar a solicitação."

    def __init__(
        self,
        mensagem: str | None = None,
        *,
        codigo_erro: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.mensagem = mensagem or self.mensagem_padrao
        if codigo_erro:
            self.codigo_erro = codigo_erro
        self.headers = dict(headers) if headers else None
        super().__init__(self.mensagem)


class NaoAutenticadoError(ErroSegurancaGeoportal):
    """Credencial ausente, expirada ou inválida."""

    codigo_erro = "NAO_AUTENTICADO"
    status_http = 401
    mensagem_padrao = "Autenticação obrigatória para acessar este recurso."


class ContaInativaOuBloqueadaError(ErroSegurancaGeoportal):
    """Conta de usuário com status_conta diferente de ATIVA."""

    codigo_erro = "CONTA_NAO_ATIVA"
    status_http = 403
    mensagem_padrao = "Acesso negado: conta inativa ou bloqueada no servidor."


class AcessoNegadoError(ErroSegurancaGeoportal):
    """Negação genérica fail-closed por política RBAC/ABAC."""

    codigo_erro = "ACESSO_NEGADO"
    status_http = 403
    mensagem_padrao = "Você não possui permissão para realizar esta operação."


class SegregacaoAdminError(ErroSegurancaGeoportal):
    """Bloqueio server-side de segregação de funções para o perfil ADMIN."""

    codigo_erro = "VIOLACAO_SEGREGACAO_ADMIN"
    status_http = 403
    mensagem_padrao = (
        "Operação bloqueada por segregação de funções: o perfil ADMIN não pode "
        "baixar, recortar ou visualizar tiles de cenas RESTRITA."
    )


class CenaRestritaRequerLiberacaoError(ErroSegurancaGeoportal):
    """Cena descoberta na grade de 0,5° mas ainda sem liberação formal."""

    codigo_erro = "LIBERACAO_ACESSO_OBRIGATORIA"
    status_http = 403
    mensagem_padrao = (
        "Esta cena possui classificação RESTRITA. Solicite liberação formal de acesso "
        "antes de visualizar ou baixar o conteúdo."
    )


class RecursoNaoEncontradoError(ErroSegurancaGeoportal):
    """Recurso inexistente ou omitido em escopo SILENCIOSO."""

    codigo_erro = "RECURSO_NAO_ENCONTRADO"
    status_http = 404
    mensagem_padrao = "Recurso não encontrado."


class RequisicaoInvalidaError(ErroSegurancaGeoportal):
    """Parâmetros de entrada inválidos."""

    codigo_erro = "REQUISICAO_INVALIDA"
    status_http = 400
    mensagem_padrao = "Parâmetros de requisição inválidos."


class LimiteUploadExcedidoError(ErroSegurancaGeoportal):
    """Arquivo enviado excede o limite máximo configurado (MAX_GEO_UPLOAD_MB)."""

    codigo_erro = "LIMITE_UPLOAD_EXCEDIDO"
    status_http = 413
    mensagem_padrao = "O arquivo enviado excede o limite máximo permitido."


class ConteudoMaliciosoDetectadoError(ErroSegurancaGeoportal):
    """Payload geoespacial rejeitado por conter padrão malicioso (XXE/XSS/prototype pollution/SSRF)."""

    codigo_erro = "CONTEUDO_GEO_MALICIOSO"
    status_http = 400
    mensagem_padrao = "Conteúdo potencialmente malicioso detectado no arquivo enviado."

    def __init__(
        self,
        mensagem: str | None = None,
        *,
        codigo_erro: str | None = None,
        categoria_etir: str = "UPLOAD_GEO_MALICIOSO",
    ) -> None:
        self.categoria_etir = categoria_etir
        super().__init__(mensagem, codigo_erro=codigo_erro)


class ArquivoGeoInvalidoError(ErroSegurancaGeoportal):
    """Arquivo .geojson ou .kml inválido sintaticamente ou topologicamente."""

    codigo_erro = "ARQUIVO_GEO_INVALIDO"
    status_http = 422
    mensagem_padrao = "O arquivo geoespacial informado é inválido."


class StorageIndisponivelError(ErroSegurancaGeoportal):
    """Storage S3-compatível não configurado ou inacessível (fail-closed)."""

    codigo_erro = "STORAGE_INDISPONIVEL"
    status_http = 503
    mensagem_padrao = "Serviço de armazenamento de objetos temporariamente indisponível."


class TileServicoIndisponivelError(ErroSegurancaGeoportal):
    """Falha ao obter tile ou metadado raster do servidor interno de tiles."""

    codigo_erro = "SERVICO_TILES_INDISPONIVEL"
    status_http = 502
    mensagem_padrao = "Serviço interno de renderização de tiles indisponível."


class TransicaoEstadoPedidoInvalidaError(ErroSegurancaGeoportal):
    """Transição de estado não permitida pela máquina de estados STAPI."""

    codigo_erro = "TRANSICAO_ESTADO_INVALIDA"
    status_http = 409
    mensagem_padrao = "Transição de status inválida para o estado atual do pedido."


class ConflitoIngestaoCenaError(ErroSegurancaGeoportal):
    """Conflito ou pré-condição ausente ao catalogar cena ingerida no acervo STAC."""

    codigo_erro = "CONFLITO_INGESTAO_CENA"
    status_http = 409
    mensagem_padrao = "Conflito ao catalogar a cena ingerida no acervo STAC."


class EntregaExpiradaError(ErroSegurancaGeoportal):
    """Entrega temporária em staging-deliveries com TTL encerrado (410 GONE)."""

    codigo_erro = "ENTREGA_STAGING_EXPIRADA"
    status_http = 410
    mensagem_padrao = (
        "A entrega temporária em staging expirou (TTL encerrado). Solicite novo preparo."
    )


class JobEntregaNaoProntoError(ErroSegurancaGeoportal):
    """Tentativa de download de job ainda não finalizado ou falho."""

    codigo_erro = "ENTREGA_NAO_DISPONIVEL"
    status_http = 409
    mensagem_padrao = "O pacote de entrega ainda não está pronto para download."


class RangeInvalidoError(ErroSegurancaGeoportal):
    """Cabeçalho HTTP Range inválido ou fora dos limites do artefato (416)."""

    codigo_erro = "RANGE_BYTES_INVALIDO"
    status_http = 416
    mensagem_padrao = "Intervalo de bytes (Range) inválido ou fora dos limites do arquivo."

    def __init__(
        self,
        mensagem: str | None = None,
        *,
        total_bytes: int | None = None,
    ) -> None:
        headers = {"Content-Range": f"bytes */{total_bytes}"} if total_bytes is not None else None
        super().__init__(mensagem, headers=headers)


class ConflitoIntegridadeAdminError(ErroSegurancaGeoportal):
    """Operação administrativa bloqueada por integridade referencial ou governança."""

    codigo_erro = "CONFLITO_INTEGRIDADE_ADMIN"
    status_http = 409
    mensagem_padrao = (
        "Operação administrativa bloqueada por restrição de integridade ou governança."
    )


class FilaExecucaoIndisponivelError(ErroSegurancaGeoportal):
    """Executor assíncrono externo (ex.: Celery/Redis) não disponível neste ambiente."""

    codigo_erro = "EXECUTOR_FILA_INDISPONIVEL"
    status_http = 503
    mensagem_padrao = "Executor assíncrono externo não configurado neste ambiente (fail-closed)."
