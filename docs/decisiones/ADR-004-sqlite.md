# ADR-004 · SQLite para el estado local del gateway

- **Estado:** aceptada
- **Fecha:** 2026-12-13
- **Tarea:** #22 (historia #7 · HT02)

## Contexto

El gateway debe conservar tres tipos de datos que cambian con cada acción:

- las **solicitudes de aprobación**, que deben sobrevivir a reinicios porque se resuelven
  horas después;
- el **registro de auditoría**, de solo inserción y encadenado con hash (invariante 5);
- la **bóveda** de tokens con los valores reales cifrados ([ADR-003](ADR-003-gemini-provider.md)).

Los datos de negocio (clientes, oportunidades, facturas) **no** se guardan aquí: Odoo es la
fuente única de verdad y el gateway solo guarda referencias (por ejemplo, `account.move 57`).

## Alternativas consideradas

| Alternativa | Comentario |
|---|---|
| **SQLite** (relacional, archivo local) | Sin servidor ni costo; transacciones ACID, restricciones `CHECK` y *triggers* para impedir `UPDATE`/`DELETE` en la auditoría |
| PostgreSQL (servidor) | Más robusto con muchos usuarios, pero agrega un servicio que el prototipo no necesita |
| Documental o clave-valor | Útil si la estructura varía; aquí es fija y la cadena de hash exige insertar en orden con integridad fuerte |

## Decisión

1. **SQLite** en `data/gateway.db` (ignorado por git), con tres tablas:

   | Tabla | Contenido | Restricciones clave |
   |---|---|---|
   | `approvals` | Solicitudes de aprobación | `status` con `CHECK` (pendiente, aprobada, rechazada, expirada, ejecutada, fallida); argumentos enmascarados en JSON |
   | `audit_log` | Registro de decisiones | Solo inserción (*triggers* rechazan `UPDATE` y `DELETE`); `prev_hash` y `hash` SHA-256, `hash` único; `solicitud_id` referencia a `approvals` |
   | `vault` | Token → valor real cifrado | `ciphertext` con Fernet; `token` y `digest` (HMAC) únicos; sin relación con las otras tablas |

2. **Concurrencia:** modo **WAL** y transacción exclusiva para cada inserción en la auditoría,
   de modo que dos entradas nunca comparten el mismo `prev_hash`.
3. **Columnas JSON** para argumentos y registros de Odoo, cuya forma depende de la herramienta.
4. La configuración definida por personas (políticas, conectores, datos sensibles, usuarios)
   **no** va en SQLite sino en YAML versionado en `config/`.

## Consecuencias

- **Positivas:**
  - Sin infraestructura adicional; la base es un archivo.
  - La integridad de la auditoría se apoya en el motor (*triggers*) y en la cadena de hash,
    que detecta una alteración aunque alguien eluda los *triggers* editando el archivo.
- **Negativas:**
  - Un solo escritor a la vez; suficiente para un prototipo con un gateway.
  - Respaldar `data/gateway.db` no basta: sin `VAULT_KEY` la tabla `vault` es ilegible. La base
    y la clave se respaldan por separado.
- **Riesgo:** alguien con acceso al archivo puede borrarlo completo. La cadena de hash detecta
  modificaciones, no la pérdida total; para el prototipo se acepta.
