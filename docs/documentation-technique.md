# TaskFlow : documentation technique

Ce document présente les composants de TaskFlow et les technologies qu'ils utilisent :
ce que fait chaque brique, pourquoi elle a été choisie et où la trouver dans le dépôt.
Le [README](../README.md) sert de référence pour les commandes, et le
[guide de déploiement](../README.test_deploy.md) détaille Kubernetes et Istio pas à pas.

## Sommaire

1. [Vue d'ensemble](#1-vue-densemble)
2. [Les microservices FastAPI](#2-les-microservices-fastapi)
3. [Authentification par JWT](#3-authentification-par-jwt)
4. [Communication synchrone : REST](#4-communication-synchrone--rest)
5. [Communication asynchrone : RabbitMQ](#5-communication-asynchrone--rabbitmq)
6. [Données : PostgreSQL et Tortoise ORM](#6-données--postgresql-et-tortoise-orm)
7. [Frontend Angular](#7-frontend-angular)
8. [API Gateway Nginx](#8-api-gateway-nginx)
9. [Docker et Docker Compose](#9-docker-et-docker-compose)
10. [Kubernetes](#10-kubernetes)
11. [Istio, le service mesh](#11-istio-le-service-mesh)
12. [Sécurité du cluster](#12-sécurité-du-cluster)
13. [Intégration continue et chaîne d'approvisionnement](#13-intégration-continue-et-chaîne-dapprovisionnement)
14. [Correspondance avec la grille du projet](#14-correspondance-avec-la-grille-du-projet)

---

## 1. Vue d'ensemble

TaskFlow est une application de gestion de tâches collaborative, dans l'esprit de Trello.
Un utilisateur crée des **espaces de travail**, y invite des **membres**, et chaque espace
contient des **tâches** affichées sur un tableau kanban (*À faire*, *En cours*, *Terminé*).
Un onglet de **statistiques** résume l'avancement de l'espace.

L'application est découpée en quatre microservices. Chacun possède son domaine et sa base
de données :

| Service | Domaine | Données propres | Parle à |
|---|---|---|---|
| **UserService** | Comptes, connexion, émission des JWT | `users_db` | Personne |
| **WorkspaceService** | Espaces, membres, rôles | `workspaces_db` | UserService (REST), RabbitMQ (publie) |
| **TaskService** | Tâches | `tasks_db` | WorkspaceService (REST), RabbitMQ (publie et consomme) |
| **AnalyticsService** | Statistiques (projection) | `analytics_db` | WorkspaceService (REST), RabbitMQ (consomme) |

Autour d'eux :

- un **frontend Angular**, servi par Nginx ;
- une **API Gateway Nginx**, point d'entrée unique ;
- **PostgreSQL** pour les données, et **RabbitMQ** pour les événements.

```mermaid
flowchart LR
    nav([Navigateur]) --> ig[Istio ingress<br/>ou port 8080]
    ig --> gw[API Gateway<br/>Nginx]
    gw -->|/| fe[Frontend Angular]
    gw -->|/api/auth, /api/users| us[UserService]
    gw -->|/api/workspaces| ws[WorkspaceService]
    gw -->|/api/tasks| ts[TaskService]
    gw -->|/api/analytics| as[AnalyticsService]
    ws -. REST .-> us
    ts -. REST .-> ws
    as -. REST .-> ws
    ws == événements ==> mq{{RabbitMQ}}
    ts == événements ==> mq
    mq == événements ==> ts
    mq == événements ==> as
    us & ws & ts & as --- pg[(PostgreSQL<br/>une base par service)]
```

L'application tourne de deux façons :

| Mode | Usage | Commande |
|---|---|---|
| **Docker Compose** | Développement, démonstration rapide | `docker compose up -d --build --wait` |
| **Kubernetes (Minikube) + Istio** | Déploiement « cible », avec service mesh et observabilité | `bash scripts/k8s.sh up` |

---

## 2. Les microservices FastAPI

### Technologies

| Technologie | Rôle |
|---|---|
| **Python 3.12** | Langage des quatre services |
| **FastAPI** | Framework web asynchrone. Il génère la documentation OpenAPI (Swagger) à partir des types Python. |
| **Pydantic v2** | Validation des requêtes et des réponses (`schemas.py`), et lecture de la configuration (`pydantic-settings`, `config.py`) |
| **Uvicorn** | Serveur ASGI qui exécute l'application |
| **Tortoise ORM** + **asyncpg** | ORM asynchrone vers PostgreSQL (voir [section 6](#6-données--postgresql-et-tortoise-orm)) |
| **httpx** | Client HTTP asynchrone pour les appels REST entre services |
| **aio-pika** | Client RabbitMQ (AMQP 0-9-1) asynchrone |
| **PyJWT** | Création et vérification des jetons JWT |
| **pytest**, **Ruff** | Tests et qualité du code |

Tout le code est **asynchrone** (`async`/`await`). Un service peut ainsi attendre la base,
un autre service ou RabbitMQ sans bloquer les autres requêtes.

### Organisation d'un service

Les quatre services suivent la même structure, par exemple
[services/task-service](../services/task-service) :

| Fichier | Contenu |
|---|---|
| `app/main.py` | Création de l'application FastAPI, `lifespan` : connexion à la base, client HTTP, relais outbox, consommateur RabbitMQ. Route `/health`. |
| `app/config.py` | Paramètres lus dans les variables d'environnement (`DATABASE_URL`, `JWT_SECRET`, `RABBITMQ_URL`…) |
| `app/models.py` | Tables (modèles Tortoise) |
| `app/schemas.py` | Contrats d'entrée et de sortie de l'API (Pydantic) |
| `app/routers.py` | Routes REST |
| `app/security.py` | Vérification du JWT, dépendance `AuthenticatedUser` |
| `app/clients.py` | Client REST vers un autre service |
| `app/messaging.py` | Publication et consommation RabbitMQ, retries, DLQ |
| `app/outbox.py` | *Transactional outbox* (services émetteurs) |
| `app/events.py` | Traitement des événements reçus (services consommateurs) |
| `tests/` | Tests pytest, avec une base SQLite en mémoire et des faux clients |

La documentation interactive de chaque service est publiée à travers la gateway :
`http://localhost:8080/api/<users|workspaces|tasks|analytics>/docs`.

### Rôle de chaque service

- **UserService** : inscription, connexion et profil. Les mots de passe sont hachés en
  **PBKDF2-SHA256** avec 390 000 itérations et un sel aléatoire, comparés en temps constant
  ([passwords.py](../services/user-service/app/passwords.py)). C'est le seul service qui
  **émet** des JWT.
- **WorkspaceService** : espaces et membres, avec trois rôles (`owner`, `admin`,
  `member`). Pour ajouter un membre par son email, il interroge UserService en REST. Un
  utilisateur qui n'est pas membre reçoit une 404 plutôt qu'une 403, pour ne pas révéler
  quels espaces existent.
- **TaskService** : tâches (titre, description, statut, priorité, personne assignée,
  échéance). Avant toute opération, il demande à WorkspaceService si l'utilisateur est
  membre de l'espace. Il renseigne `completed_at` quand une tâche passe à `done`. Il
  consomme `workspace.deleted` pour supprimer les tâches d'un espace supprimé.
- **AnalyticsService** : statistiques (répartition par statut et par priorité, taux de
  complétion, retards, charge par personne, activité récente). Il ne lit **jamais** la
  base de TaskService : il construit sa propre copie des données à partir des événements
  (voir la [projection](#la-projection-cqrs-danalyticsservice)).

---

## 3. Authentification par JWT

Un **JSON Web Token** est un jeton signé, qui contient des informations (*claims*) sur
l'utilisateur. Le serveur peut vérifier qu'il n'a pas été modifié sans consulter de base
de données.

```mermaid
sequenceDiagram
    actor U as Navigateur
    participant US as UserService
    participant TS as TaskService
    U->>US: POST /api/auth/login (email, mot de passe)
    US->>US: vérifie le hash PBKDF2
    US-->>U: JWT signé HS256 {sub, email, name, iss, exp}
    U->>TS: GET /api/tasks/mine<br/>Authorization: Bearer <JWT>
    TS->>TS: vérifie signature, émetteur et expiration<br/>avec le secret partagé
    TS-->>U: 200 tâches
```

- **Algorithme HS256** : signature HMAC-SHA256 avec un secret partagé (`JWT_SECRET`),
  connu de tous les services ([security.py](../services/user-service/app/security.py)).
- **Claims** : `sub` (identifiant), `email`, `name`, `iat`, `exp` (expiration) et `iss`
  (`taskflow-user-service`, vérifié à la réception).
- **Avantage** : un service authentifie une requête **sans appeler UserService**. Il n'y
  a pas de point de défaillance central et pas d'aller-retour réseau supplémentaire.
- **Propagation** : lors d'un appel entre services, le JWT de l'utilisateur est transmis
  tel quel. Le service appelé applique ses propres règles d'accès, comme si l'utilisateur
  l'appelait directement.
- **Côté front** : un intercepteur Angular ajoute l'en-tête `Authorization` à chaque
  requête, et déconnecte l'utilisateur sur une réponse 401.

---

## 4. Communication synchrone : REST

Les services s'appellent en **HTTP/JSON** avec `httpx`, quand ils ont besoin d'une
réponse immédiate :

| Appelant | Appelé | Route | But |
|---|---|---|---|
| WorkspaceService | UserService | `GET /api/users/lookup?email=` | Trouver l'utilisateur à ajouter comme membre |
| TaskService | WorkspaceService | `GET /api/workspaces/{id}/members/{userId}` | Vérifier l'appartenance de l'auteur et de la personne assignée |
| AnalyticsService | WorkspaceService | idem | Vérifier qu'on a le droit de voir les statistiques |

Le client ([clients.py](../services/task-service/app/clients.py)) traduit les pannes en
codes HTTP clairs : **503** si WorkspaceService est injoignable, **502** s'il répond une
erreur. Sous Kubernetes, Istio ajoute un **timeout** de 5 s et des **retries** sur ces
appels ([resilience.yaml](../k8s/istio/resilience.yaml)), sans changer le code.

Les noms d'hôte (`http://workspace-service:8000`) sont résolus par le DNS de Docker
Compose ou de Kubernetes : c'est la **découverte de services**.

---

## 5. Communication asynchrone : RabbitMQ

### Pourquoi des événements ?

Certaines réactions n'ont pas besoin d'être immédiates, et ne doivent pas coupler les
services entre eux. Quand une tâche change, TaskService **annonce** le fait
(`task.updated`) sans savoir qui l'écoute. AnalyticsService met à jour ses statistiques
de son côté. Si AnalyticsService est arrêté, TaskService continue de fonctionner, et les
messages attendent dans la file.

### RabbitMQ

**RabbitMQ** est un *message broker* qui implémente le protocole **AMQP**. Les
producteurs publient dans un **exchange**, qui copie chaque message dans les **queues**
abonnées, selon leur **routing key**.

- Exchange **`taskflow.events`** de type **topic**, durable : une queue s'abonne avec un
  motif, par exemple `task.*` ou `workspace.*`.
- Messages **persistants** : ils survivent à un redémarrage du broker.
- Une queue par consommateur : `task-service.workspace-events` (abonnée à `workspace.deleted`) et
  `analytics-service.events` (abonnée à `task.*` et `workspace.*`).
- Console d'administration : http://localhost:15672 en Docker Compose.

| Événement | Publié par | Consommé par | Effet |
|---|---|---|---|
| `workspace.created`, `updated`, `member_added`, `member_removed` | WorkspaceService | AnalyticsService | Journal d'activité |
| `workspace.deleted` | WorkspaceService | TaskService, AnalyticsService | Purge des tâches et des statistiques de l'espace |
| `task.created`, `task.updated` | TaskService | AnalyticsService | Mise à jour de la projection |
| `task.deleted` | TaskService | AnalyticsService | Retrait de la projection |

Chaque message a la même enveloppe JSON :

```json
{"event_id": "8b0c…", "event": "task.updated", "occurred_at": "2026-12-08T10:21:48+00:00",
 "actor_id": 1, "data": {"id": 42, "workspace_id": 7, "status": "done", "...": "..."}}
```

### Fiabilité : livraison « au moins une fois »

Trois mécanismes évitent de perdre un événement :

1. **Transactional outbox** (côté émetteur,
   [outbox.py](../services/task-service/app/outbox.py)). La route n'envoie rien à
   RabbitMQ. Elle écrit l'événement dans une table `outbox_events`, **dans la même
   transaction** que la donnée métier. Un relais, en tâche de fond, publie ensuite les
   événements en attente, attend la confirmation du broker (*publisher confirms*), puis
   les marque publiés. Si RabbitMQ est arrêté, les requêtes réussissent quand même, et les
   événements partent à son retour.
2. **Retries puis dead-letter queue** (côté consommateur,
   [messaging.py](../services/task-service/app/messaging.py)). Un message dont le
   traitement échoue passe dans `<queue>.retry`, où il attend 5 s (TTL) avant de revenir.
   Après 4 tentatives, ou tout de suite s'il est invalide, il est rangé dans `<queue>.dlq`
   pour qu'un humain l'examine.
3. **Idempotence** (côté AnalyticsService,
   [events.py](../services/analytics-service/app/events.py)). Un même message peut arriver
   deux fois. Chaque `event_id` traité est enregistré dans `processed_events`, dans la
   même transaction que la mise à jour : un doublon est ignoré.

### La projection CQRS d'AnalyticsService

**CQRS** (*Command Query Responsibility Segregation*) sépare le modèle qui **écrit** les
données du modèle qui les **lit**. TaskService détient les tâches (écriture).
AnalyticsService en garde une **projection** : il ne conserve que les champs utiles aux
statistiques ([models.py](../services/analytics-service/app/models.py)) :

| Table | Contenu |
|---|---|
| `task_snapshots` | Dernier état connu de chaque tâche : espace, statut, priorité, personne assignée, échéance, dates. Ni la description ni l'auteur ne sont copiés. |
| `activity_events` | Journal lisible (« Tâche créée : … ») pour l'activité récente |
| `processed_events` | Événements déjà appliqués (déduplication) |

Le calcul des statistiques ([stats.py](../services/analytics-service/app/stats.py)) se fait
sur ces tables, sans aucun appel à TaskService.

---

## 6. Données : PostgreSQL et Tortoise ORM

- **PostgreSQL 17** : une seule instance, mais **une base par service** (*database per
  service*). Le script [init-databases.sh](../infra/postgres/init-databases.sh) crée
  `users_db`, `workspaces_db`, `tasks_db` et `analytics_db` au premier démarrage.
- **Aucune clé étrangère entre services** : TaskService stocke `workspace_id` et
  `assignee_id` comme de simples entiers. Chaque service peut ainsi évoluer, être déployé
  ou changer de base sans toucher aux autres.
- **Tortoise ORM** : ORM asynchrone inspiré de Django. Les modèles sont des classes
  Python ([models.py](../services/task-service/app/models.py)), et les requêtes
  s'écrivent `await Task.filter(workspace_id=7)`. Les tables sont créées au démarrage
  (`generate_schemas=True`).
- **Transactions** : `async with in_transaction():` regroupe la donnée et l'événement de
  l'outbox, qui sont validés ou annulés ensemble.
- **Persistance** : un volume Docker nommé (`postgres-data`) en Compose, un
  **PersistentVolumeClaim** créé par le StatefulSet sous Kubernetes.
- **Tests** : la même couche ORM tourne sur SQLite en mémoire, sans PostgreSQL.

---

## 7. Frontend Angular

| Technologie | Usage |
|---|---|
| **Angular 22** | Composants *standalone*, **signals** pour l'état, mode *zoneless*, nouveau *control flow* (`@if`, `@for`), routes chargées à la demande |
| **Angular Material 3** | Composants graphiques (cartes, dialogues, formulaires, onglets) |
| **Angular CDK** | Glisser-déposer du tableau kanban |
| **RxJS** | Appels HTTP |
| **Vitest**, **ESLint**, **Prettier** | Tests, analyse et formatage du code |

Écrans ([app.routes.ts](../frontend/src/app/app.routes.ts)) : connexion, inscription,
liste des espaces, détail d'un espace (kanban, membres, statistiques), et « Mes tâches ».
Des *guards* protègent les pages réservées aux utilisateurs connectés.

Le front n'appelle que des URL relatives (`/api/...`) : en production, la gateway les
route vers les services. En développement, `ng serve` utilise
[proxy.conf.json](../frontend/proxy.conf.json). L'image Docker compile l'application en
mode production puis la sert avec **Nginx non-root**, avec un *fallback* vers `index.html`
pour les routes Angular.

---

## 8. API Gateway Nginx

Une **API Gateway** est le point d'entrée unique de l'application. Le navigateur ne
connaît qu'une adresse, et la gateway route chaque requête vers le bon service
([gateway/nginx.conf](../gateway/nginx.conf)) :

| Préfixe | Destination |
|---|---|
| `/api/auth`, `/api/users` | UserService |
| `/api/workspaces` | WorkspaceService |
| `/api/tasks` | TaskService |
| `/api/analytics` | AnalyticsService |
| autre `/api/...` | 404 JSON |
| `/` | Frontend Angular |

Elle ajoute aussi :

- un identifiant **`X-Request-ID`** à chaque requête, pour suivre un appel dans les logs ;
- les en-têtes `X-Forwarded-*`, qui transmettent l'adresse du client ;
- une limite de taille des requêtes (1 Mo) ;
- une route de santé `/gateway/health`.

Sous Kubernetes, l'**Istio Ingress Gateway** se place devant elle (voir
[section 11](#11-istio-le-service-mesh)). La gateway Nginx envoie le nom du service cible
dans l'en-tête `Host` : le sidecar Istio peut ainsi appliquer ses règles (mTLS, retries)
à chaque arc gateway → service.

---

## 9. Docker et Docker Compose

### Les images

Le projet produit **six images** : les quatre services, le frontend et la gateway.
Le [Dockerfile de TaskService](../services/task-service/Dockerfile) montre les bonnes
pratiques communes :

| Pratique | Intérêt |
|---|---|
| **Build multi-stage** | Les dépendances sont installées dans un étage `builder`, et seul l'environnement virtuel est copié dans l'image finale. Le front est compilé avec Node, puis seuls les fichiers statiques passent dans Nginx. |
| **Image de base épinglée par digest** (`python:3.12-slim@sha256:…`) | On sait exactement quelle image de base est utilisée. Dependabot propose les mises à jour. |
| **Utilisateur non-root** (`USER app`, `nginx-unprivileged`) | Un attaquant qui prend le contrôle du processus n'est pas root dans le conteneur. |
| **Ordre des couches** | `requirements.txt` est copié avant le code : modifier le code ne réinstalle pas les dépendances. |
| **`.dockerignore`** | Ni tests, ni caches, ni secrets dans le contexte de build |
| **`HEALTHCHECK`** | Docker sait si le conteneur répond vraiment, pas seulement s'il tourne. |
| **Configuration par variables d'environnement** | La même image sert partout (principe *12-factor*). Aucun secret n'est intégré à l'image. |

### Docker Compose

[docker-compose.yml](../docker-compose.yml) décrit toute la stack : PostgreSQL, RabbitMQ,
les quatre services, le front et la gateway.

- Un réseau privé `backend` : **seul le port 8080** de la gateway est exposé, plus la
  console RabbitMQ pour le développement.
- `depends_on` avec `condition: service_healthy` : les services attendent que
  PostgreSQL et RabbitMQ soient prêts.
- Des ancres YAML (`x-service`, `x-service-env`) factorisent la configuration commune.
- Un volume nommé conserve les données PostgreSQL.

---

## 10. Kubernetes

**Kubernetes** orchestre des conteneurs sur un cluster : il les démarre, les redémarre
s'ils tombent, les met à l'échelle et leur fournit réseau et stockage. Le projet utilise
**Minikube**, un cluster Kubernetes local à un nœud. Les manifestes sont dans
[k8s/](../k8s), et assemblés par **Kustomize** ([kustomization.yaml](../k8s/base/kustomization.yaml)).

| Objet Kubernetes | Utilisation dans TaskFlow | Fichier |
|---|---|---|
| **Namespace** | `taskflow`, avec le label `istio-injection: enabled` | [namespace.yaml](../k8s/namespace.yaml) |
| **Deployment** | Les quatre services, le front et la gateway. Kubernetes maintient le nombre de pods voulu et remplace un pod qui tombe. | [applications.yaml](../k8s/base/applications.yaml), [edge.yaml](../k8s/base/edge.yaml) |
| **Service** (ClusterIP) | Nom DNS stable et répartition de charge vers les pods (`workspace-service:8000`) | idem |
| **StatefulSet** + **PersistentVolumeClaim** | PostgreSQL et RabbitMQ : identité stable et volume persistant, qui survit au redémarrage du pod | [postgres.yaml](../k8s/base/postgres.yaml), [rabbitmq.yaml](../k8s/base/rabbitmq.yaml) |
| **ConfigMap** | Configuration non sensible (URL des services, script d'initialisation PostgreSQL) | [configmap.yaml](../k8s/base/configmap.yaml) |
| **Secret** | Mots de passe PostgreSQL et RabbitMQ, secret JWT. Générés par [k8s_secrets.py](../scripts/k8s_secrets.py), **jamais commités** | — |
| **Sondes** `startup`, `readiness`, `liveness` | Le trafic n'arrive qu'aux pods prêts, et un pod bloqué est redémarré. | Tous les Deployments |
| **Requests / limits** | Réservation de CPU et de mémoire, plafond mémoire par pod | idem |
| **ServiceAccount**, **Role**, **RoleBinding** | RBAC (voir [section 12](#12-sécurité-du-cluster)) | [rbac.yaml](../k8s/base/rbac.yaml) |

Les images sont construites localement puis chargées dans Minikube
(`minikube image load`, `imagePullPolicy: Never`). Le script
[scripts/k8s.sh](../scripts/k8s.sh) automatise tout : cluster, Istio, images,
manifestes, outils d'observation.

Démonstrations possibles (détaillées dans le [guide](../README.test_deploy.md#6-démonstrations-kubernetes-et-istio)) :

- **mise à l'échelle** : `kubectl scale deployment/task-service --replicas=2` ;
- **auto-réparation** : supprimer un pod, Kubernetes en recrée un.

---

## 11. Istio, le service mesh

Un **service mesh** ajoute à côté de chaque pod un proxy (**Envoy**), appelé *sidecar*.
Tout le trafic entre services passe par ces proxies. Le mesh peut alors chiffrer, router,
réessayer et mesurer les appels **sans modifier le code des services**. Un pod TaskFlow
affiche `2/2` conteneurs : l'application et son sidecar.

| Fonction | Objet Istio | Fichier |
|---|---|---|
| **Point d'entrée** du cluster | `Gateway` + `VirtualService` vers la gateway Nginx | [gateway.yaml](../k8s/istio/gateway.yaml) |
| **Timeout et retries** vers WorkspaceService | `VirtualService` | [resilience.yaml](../k8s/istio/resilience.yaml) |
| **Chiffrement mTLS** obligatoire entre sidecars | `PeerAuthentication` en mode `STRICT` | [mtls.yaml](../k8s/istio/mtls.yaml) |
| **Circuit breaker** : limite de connexions et éjection des instances en erreur | `DestinationRule` | [circuit-breaker.yaml](../k8s/istio/circuit-breaker.yaml) |
| **Injection de pannes** : erreurs 503 et délais artificiels | `VirtualService` | [fault-injection.yaml](../k8s/istio/fault-injection.yaml) |
| **Traces distribuées** vers Jaeger | `Telemetry` | [tracing.yaml](../k8s/istio/tracing.yaml) |

Outils d'observation installés avec Istio :

| Outil | Ce qu'il montre |
|---|---|
| **Kiali** | Graphe des services en temps réel : trafic, erreurs, cadenas mTLS, circuit breaker |
| **Prometheus** | Métriques collectées par les sidecars (requêtes, latences, codes HTTP) |
| **Grafana** | Tableaux de bord construits sur ces métriques |
| **Jaeger** | Trace d'une requête à travers la gateway et les services |

PostgreSQL et RabbitMQ n'ont pas de sidecar : ils parlent des protocoles TCP propres
(PostgreSQL, AMQP), et Istio les laisse communiquer en clair avec les services.

---

## 12. Sécurité du cluster

| Couche | Mesure |
|---|---|
| **Utilisateurs** | Mots de passe hachés (PBKDF2), JWT signés et à durée limitée, contrôle d'appartenance à chaque requête |
| **Conteneurs** | Utilisateur non-root, images minimales (`slim`, `alpine`), images de base épinglées par digest |
| **Secrets** | Secret Kubernetes généré localement, jamais dans Git ni dans les images. **Gitleaks** analyse tout l'historique Git en CI. |
| **Réseau** | mTLS strict entre sidecars : les échanges sont chiffrés, et chaque service prouve son identité par un certificat géré par Istio |
| **API Kubernetes (RBAC)** | Voir ci-dessous |
| **Images publiées** | Signées avec Cosign, accompagnées d'un SBOM et d'une attestation de provenance, et analysées par Trivy (voir [section 13](#13-intégration-continue-et-chaîne-dapprovisionnement)) |

### RBAC

Le **RBAC** (*Role-Based Access Control*) décide qui peut faire quoi sur l'API
Kubernetes. Une identité (utilisateur, groupe ou **ServiceAccount**) reçoit des droits
par un **RoleBinding**, qui la lie à un **Role** : une liste de verbes (`get`, `list`,
`patch`…) autorisés sur des ressources (`pods`, `deployments`…), dans un namespace.

[rbac.yaml](../k8s/base/rbac.yaml) applique le **principe du moindre privilège** :

| Identité | Droits |
|---|---|
| Un ServiceAccount **par pod** (`user-service`, `task-service`, `postgres`…) | **Aucun.** Les applications n'appellent jamais l'API Kubernetes, donc leur jeton n'est même pas monté (`automountServiceAccountToken: false`). Un attaquant qui prendrait le contrôle d'un pod ne trouverait aucun identifiant pour piloter le cluster. Le compte `default` est verrouillé de la même manière. |
| `taskflow-viewer` | Lecture seule : pods, logs, services, déploiements, ConfigMaps, objets Istio. Pas les `Secret`. |
| `taskflow-operator` | Opérations courantes : mettre à jour et mettre à l'échelle les déploiements, supprimer un pod, modifier les règles de routage Istio. Ni `Secret`, ni `exec` dans un pod, ni modification du RBAC ou du mTLS. |

Un ServiceAccount par pod a un second intérêt : Istio en tire l'**identité mTLS** de
chaque service (`spiffe://cluster.local/ns/taskflow/sa/task-service`). C'est la base pour
écrire des `AuthorizationPolicy`, qui disent quel service a le droit d'en appeler un
autre.

Vérification : `bash scripts/k8s.sh rbac` interroge l'API avec
`kubectl auth can-i --as=system:serviceaccount:taskflow:<compte>` et compare chaque
réponse à celle attendue.

---

## 13. Intégration continue et chaîne d'approvisionnement

### GitHub Actions

Six workflows dans [.github/workflows](../.github/workflows) :

| Workflow | Contrôles |
|---|---|
| [services.yml](../.github/workflows/services.yml) | Pour chacun des quatre services : tests pytest avec couverture, qualité Ruff, puis build de l'image, smoke test et scan Trivy |
| [frontend.yml](../.github/workflows/frontend.yml) | Tests Vitest, ESLint, Prettier, build de production, image Docker |
| [integration.yml](../.github/workflows/integration.yml) | Toute la stack Docker Compose démarrée en CI, avec un scénario de bout en bout. Politique d'épinglage des dépendances. |
| [secrets.yml](../.github/workflows/secrets.yml) | Gitleaks sur tout l'historique |
| [dependency-review.yml](../.github/workflows/dependency-review.yml) | Sur une PR : bloque une dépendance qui introduit une vulnérabilité élevée |
| [supply-chain.yml](../.github/workflows/supply-chain.yml) | Sur `main` : publication des images et preuves associées (voir ci-dessous) |

Principes appliqués : jobs `tests` et `quality` séparés ; build de l'image seulement si
les deux passent ; rapports (JUnit, couverture, Trivy) conservés comme artefacts même en
cas d'échec ; permissions minimales ; actions épinglées par SHA ; cache des dépendances ;
annulation des exécutions obsolètes. `python scripts/taskflow.py verify` rejoue les mêmes
contrôles en local.

### Chaîne d'approvisionnement (*supply chain*)

Un tag comme `latest` peut changer de contenu. Le workflow `supply-chain.yml` identifie
donc chaque image publiée par son **digest** (`sha256:…`) et y attache des preuves :

```mermaid
flowchart LR
    b[Build + push<br/>GHCR] --> d[digest]
    d --> s[SBOM<br/>Syft]
    d --> c[Signature<br/>Cosign sans clé]
    d --> p[Attestation<br/>de provenance]
    c & p & s --> v[Vérification<br/>+ scan Trivy]
```

| Élément | Rôle |
|---|---|
| **GHCR** (GitHub Container Registry) | Registry où les six images sont publiées depuis `main` |
| **SBOM** (*Software Bill of Materials*) | Inventaire de tous les paquets contenus dans l'image |
| **Cosign** (Sigstore) | Signature de l'image. Sans clé à gérer : l'identité est celle du workflow GitHub, certifiée par OIDC. |
| **Provenance** (SLSA) | Attestation qui dit quel workflow, à partir de quel commit, a produit l'image |
| **Trivy** | Scanner de vulnérabilités, lancé sur l'image publiée elle-même (`image@digest`) |
| **Dependabot** | PR hebdomadaires de mise à jour des actions et des images de base |

---

## 14. Correspondance avec la grille du projet

| Palier | Exigence | Réalisation dans TaskFlow |
|---|---|---|
| 10/20 | Une application, Dockerfile, image publiée, Deployment et Service Kubernetes | Quatre services FastAPI, six Dockerfiles, images publiées sur GHCR, [applications.yaml](../k8s/base/applications.yaml) |
| 12/20 | Gateway | Gateway Nginx et Istio Ingress Gateway |
| 14/20 | Deuxième service communiquant en REST, service mesh | Appels REST entre services, Istio (mTLS, retries, circuit breaker, Kiali) |
| 15/20 | Troisième service communiquant par événements, projection | RabbitMQ, outbox, retries et DLQ ; projection CQRS dans AnalyticsService |
| 16/20 | Base de données | PostgreSQL, une base par service, Tortoise ORM, volumes persistants |
| 18/20 | Sécuriser le cluster | RBAC, mTLS strict, Secrets, conteneurs non-root, images signées et scannées |
| Options | Front end | Angular 22 et Angular Material |
