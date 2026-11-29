# Despliegue en AWS desde cero

Guía para reproducir la plataforma en una cuenta propia de AWS, en el mismo
orden en que se hizo entre el 25 y el 28/11/2026. Las etapas 1 a 4 y parte de
la 8 son clics en la consola de AWS; el resto son comandos en las máquinas,
siempre por **Session Manager** (no hay claves SSH ni puertos de
administración abiertos).

| Etapa | Qué queda listo | Dónde |
|---|---|---|
| 1 | Región, red (VPC) y grupos de seguridad | Consola |
| 2 | Bucket S3 con los datasets | Consola |
| 3 | Roles IAM de las máquinas | Consola |
| 4 | Base de datos RDS y contraseñas en Parameter Store | Consola |
| 5 | Cluster de 4 máquinas EC2 con Hadoop y Spark | Consola y terminal |
| 6 | Base preparada, corrida completa y escalabilidad | Terminal del master |
| 7 | Modelo guardado, ingesta automática y Grafana | Terminal del master |
| 8 | Portal público en una URL fija de CloudFront | Consola y terminal |

Convenciones: `<bucket>`, `<id-master>` y similares se reemplazan por los
valores de la cuenta. Los comandos de las etapas 5 a 8 se escriben en la
terminal que abre **EC2 → la instancia → Conectar → Session Manager**.

## 1. Región, red y grupos de seguridad

1. **Región:** us-east-2 (Ohio). Es la que asigna el plan gratuito al proyecto;
   todo se crea en ella.
2. **VPC** (`VPC → Crear VPC → VPC y más`): nombre `danper-vpc`, 2 zonas de
   disponibilidad, 2 subredes públicas y 2 privadas, **sin NAT Gateway** (cobra
   por hora) y sin puntos de enlace.
3. **Grupos de seguridad** (`EC2 → Grupos de seguridad`), todos en `danper-vpc`:

   | Nombre | Entrada | Para qué |
   |---|---|---|
   | `danper-cluster` | Todo el tráfico desde el propio `danper-cluster` | Las 4 máquinas se hablan entre sí (HDFS, YARN, Spark) |
   | `danper-db` | PostgreSQL (5432) desde `danper-cluster` | Solo el cluster llega a la base |
   | `danper-web` | HTTP (80) desde la lista de prefijos `com.amazonaws.global.cloudfront.origin-facing` | Solo CloudFront llega al master (etapa 8) |

   Ninguna regla de entrada usa `0.0.0.0/0`. La salida se deja abierta (las
   máquinas descargan paquetes y llegan a S3 y a Parameter Store).

## 2. Bucket S3

1. `S3 → Crear bucket`: nombre único (por ejemplo, `danper-g07-datos-<número>`),
   en us-east-2, **bloquear todo el acceso público** y cifrado SSE-S3.
2. Subir la carpeta `datasets/` completa del equipo dentro del bucket, de modo
   que quede `s3://<bucket>/datasets/<fuente>/...` (181 archivos, unos 577 MB).

## 3. Roles IAM

`IAM → Roles → Crear rol → Servicio de AWS → EC2`:

| Rol | Permisos |
|---|---|
| `danper-master-rol` | `AmazonSSMManagedInstanceCore` y la política propia `danper-master-politica`, con el JSON de `infra/aws/iam/politica_master.json` (reemplazar el nombre del bucket y el ID de la cuenta) |
| `danper-worker-rol` | Solo `AmazonSSMManagedInstanceCore` |

`politica_master.json` deja al master leer `datasets/`, escribir en
`datasets/` (el portal sube ahí los archivos) y en `respaldos/`, leer los
parámetros `/danper/*` y descifrarlos; no puede borrar nada en S3.

**Usuario para túneles (opcional):** para ver YARN (8088) o el Spark History
Server (18080) desde una PC, crear el usuario IAM `danper-tunel` con la política
de `infra/aws/iam/politica_tunel.json` (reemplazar `ID_CUENTA` e
`ID_INSTANCIA_MASTER`) y una clave de acceso. Solo puede abrir túneles de
reenvío de puerto al master.

## 4. Base de datos y contraseñas

1. **RDS** (`RDS → Crear base de datos → Creación estándar`): PostgreSQL 16,
   plantilla de capa gratuita, `db.t4g.micro`, 20 GB, identificador
   `danper-postgres`, usuario `danper_admin`, base inicial `danper`, en
   `danper-vpc` con un grupo de subredes **privadas**, sin acceso público y con
   el grupo de seguridad `danper-db`.
2. **Parameter Store** (`Systems Manager → Parameter Store → Crear parámetro`).
   Las contraseñas como **SecureString**:

   | Parámetro | Tipo | Valor |
   |---|---|---|
   | `/danper/rds/endpoint` | String | Punto de enlace de RDS, sin el puerto |
   | `/danper/s3/bucket` | String | Nombre del bucket |
   | `/danper/rds/admin_usuario` | String | `danper_admin` |
   | `/danper/rds/admin_clave` | SecureString | Contraseña del administrador de RDS |
   | `/danper/etl_escritor/clave` | SecureString | Contraseña que tendrá `etl_escritor` |
   | `/danper/grafana_lector/clave` | SecureString | Contraseña que tendrá `grafana_lector` (sin el signo `$`) |
   | `/danper/grafana/admin_clave` | SecureString | Contraseña del administrador de Grafana |
   | `/danper/portal/clave` | SecureString | Contraseña de la página de carga (etapa 8) |

## 5. Cluster en EC2

1. **Lanzar 4 instancias** (`EC2 → Lanzar instancias`): Ubuntu Server 24.04,
   `m7i-flex.large` (2 vCPU, 8 GB), disco gp3 de 20 GB cifrado, sin par de
   claves, en una subred **pública** de `danper-vpc` (la misma zona para las 4),
   con IP pública y el grupo `danper-cluster`. Nombres: `danper-master`,
   `danper-worker-1`, `danper-worker-2` y `danper-worker-3`. Rol:
   `danper-master-rol` para el master y `danper-worker-rol` para los workers.
2. Anotar el **DNS privado** de cada una (`ip-10-0-x-x.us-east-2.compute.internal`).
3. **En cada máquina**, clonar el repositorio:

   ```bash
   sudo git clone https://github.com/vfabrizio95-oss/G07-BigData-AnaliticaAgrocomercial-Danper.git /opt/danper-repo
   cd /opt/danper-repo && sudo git switch main      # o la rama que se despliegue
   ```

4. **Instalar primero los 3 workers** y después el master (el master sube a HDFS
   las librerías de Spark y necesita los DataNodes):

   ```bash
   # en cada worker
   sudo bash infra/aws/instalar_nodo.sh worker <dns-privado-del-master>
   # en el master
   sudo bash infra/aws/instalar_nodo.sh master <dns-master> <dns-worker-1> <dns-worker-2> <dns-worker-3>
   ```

   Tarda varios minutos por máquina. Instala Java 11, Python 3.11, Hadoop
   3.3.6 y Spark 3.5.1 (verificados con SHA-512), crea el usuario `danper` y
   los servicios que arrancan solos al encender cada máquina.
5. **Comprobar el cluster** en el master:

   ```bash
   sudo -u danper bash infra/aws/estado_cluster.sh --prueba
   ```

   Debe mostrar 3 DataNodes vivos, HDFS `HEALTHY`, 3 NodeManagers con 6 GB y 2
   núcleos cada uno, y la prueba Spark Pi con executors en los 3 workers.
