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

## 6. Base de datos, corrida completa y escalabilidad

Todo en el master.

1. **Preparar RDS** (crea `etl_escritor`, `grafana_lector` y los esquemas
   `gold` y `gold_staging`, con SSL obligatorio):

   ```bash
   sudo bash infra/aws/preparar_rds.sh
   ```

2. **Corrida completa** como usuario `danper` (unos 30 minutos la primera vez):

   ```bash
   sudo -iu danper
   cd /opt/danper-repo
   source infra/aws/entorno_aws.sh
   bash infra/aws/sincronizar_datasets.sh
   python scripts/run_pipeline.py
   ```

3. **Escalabilidad** (opcional; sigue como `danper`):

   ```bash
   DANPER_SPARK_MASTER=yarn python scripts/prueba_escalabilidad.py \
       --prueba escalabilidad --factores 1000 --executores 1 2 3 --entorno aws
   ```

   Los resultados se agregan a `reportes/escalabilidad/escalabilidad.csv`
   (ver `docs/reporte_escalabilidad_gold.md`).

## 7. Modelo, ingesta automática y tablero

1. **Entrenar y guardar el modelo una sola vez** (como `danper`, con
   `entorno_aws.sh` cargado). Queda en HDFS y después solo se aplica:

   ```bash
   spark-submit scripts/modelo_abastecimiento.py
   exit
   ```

2. **Ingesta automática:** crea el servicio `danper-ingesta`, que copia de S3
   cada minuto los archivos nuevos y corre el pipeline con ellos.

   ```bash
   sudo bash infra/aws/activar_ingesta.sh
   journalctl -u danper-ingesta -f      # ver lo que hace (Ctrl+C para salir)
   ```

3. **Grafana** en Docker, conectado a RDS con `grafana_lector` y SSL:

   ```bash
   sudo bash infra/aws/iniciar_grafana.sh
   ```

   Escucha solo en `127.0.0.1:3000` del master. Antes de la etapa 8 se ve con
   un túnel desde la PC (AWS CLI y el plugin de Session Manager instalados):

   ```bash
   aws ssm start-session --target <id-master> \
       --document-name AWS-StartPortForwardingSession \
       --parameters portNumber=3000,localPortNumber=3000
   ```

## 8. Portal público en CloudFront

1. **IP elástica** (`EC2 → Direcciones IP elásticas → Asignar`), asociada al
   master. Así su nombre DNS público no cambia al apagarlo y encenderlo.
2. Agregar el grupo de seguridad **`danper-web`** (etapa 1) al master, además
   de `danper-cluster`.
3. Crear el parámetro **`/danper/portal/clave`** (etapa 4) y actualizar
   `danper-master-politica` con el `politica_master.json` vigente (permite
   `s3:PutObject` en `datasets/`).
4. **Instalar el portal** en el master:

   ```bash
   cd /opt/danper-repo && sudo git pull
   sudo bash infra/aws/instalar_portal.sh
   sudo cat /etc/danper/origen_cloudfront     # secreto para el paso 5; no compartirlo
   ```

5. **CloudFront** (`CloudFront → Crear distribución`):
   - Origen: **otro origen**, el DNS público de la IP elástica
     (`ec2-x-x-x-x.us-east-2.compute.amazonaws.com`), **solo HTTP**, puerto 80,
     tiempo de espera de respuesta de 60 s.
   - Encabezado personalizado del origen: `X-Danper-Origen` con el valor del
     paso 4.
   - Comportamiento: redirigir HTTP a HTTPS, todos los métodos
     (GET, HEAD, OPTIONS, PUT, POST, PATCH, DELETE), política de caché
     **CachingDisabled** y de solicitudes al origen **AllViewer**.
   - Sin WAF (tiene costo); nombre `danper-portal`.
6. Cuando la distribución esté **Implementada**, completar la instalación con
   su dominio:

   ```bash
   sudo bash infra/aws/instalar_portal.sh --dominio <distribucion>.cloudfront.net
   ```

7. Probar `https://<distribucion>.cloudfront.net/` (tablero),
   `/carga` (usuario `admin` y la contraseña de `/danper/portal/clave`) y
   `/estado`. La prueba completa está al inicio del README.

Pedir el DNS público del master sin pasar por CloudFront debe responder 403:
nginx rechaza las peticiones que no traen el encabezado secreto.

## Actualizar el código en el cluster

Después de un `git push` a la rama desplegada:

```bash
# en el master
sudo -iu danper git -C /opt/danper-repo pull
sudo systemctl restart danper-portal danper-ingesta
# en cada worker, solo si cambiaron scripts/ o infra/
sudo -iu danper git -C /opt/danper-repo pull
```

Un cambio en el tablero (`dashboard/grafana/dashboards/danper.json`) se carga
solo en unos 30 segundos; uno en el portal (`web/`) necesita reiniciar
`danper-portal`.

## Apagar, encender y retirar

- **Apagar:** `EC2 → Instancias → seleccionar las 4 → Detener`. HDFS, la tabla
  de control, el modelo y los servicios se conservan. RDS se puede detener
  aparte (AWS la vuelve a encender a los 7 días).
- **Encender:** iniciar las 4 instancias; los servicios de Hadoop, la ingesta,
  el portal y Grafana arrancan solos. La URL de CloudFront no cambia.
- **Retirar los datos sintéticos** después de la evaluación: borrar en la
  consola de S3 los archivos con `DEMO` de `datasets/agroindustria/` y
  ejecutar `sudo bash infra/aws/retirar_demo.sh` en el master.
- **Al terminar el curso:** deshabilitar y borrar la distribución de
  CloudFront, liberar la IP elástica (cobra mientras no esté asociada a una
  instancia encendida), terminar las instancias y borrar RDS y el bucket.
