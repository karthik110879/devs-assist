# Retrieval report

27 questions scored on their top 10 hits. 3 unanswerable questions have nothing to find, so they are not scored here.

- **recall@10**: share of the expected files and symbols that were found.
- **MRR**: 1 divided by the rank of the first correct hit, or 0 if there is none.
- **file recall@10**: share of the expected files that were found, whatever the symbol.

## Totals

| Search | recall@10 | MRR | file recall@10 |
| --- | --- | --- | --- |
| vector only | 0.609 | 0.561 | 0.699 |
| keyword only | 0.434 | 0.307 | 0.538 |
| hybrid | 0.622 | 0.589 | 0.699 |
| hybrid without vectors | 0.397 | 0.345 | 0.506 |

## recall@10 by kind

| Kind | Questions | vector only | keyword only | hybrid | hybrid without vectors |
| --- | --- | --- | --- | --- | --- |
| locate | 4 | 0.88 | 0.50 | 0.88 | 0.62 |
| explain | 3 | 0.50 | 0.17 | 0.44 | 0.33 |
| flow | 4 | 0.52 | 0.31 | 0.46 | 0.23 |
| usage | 3 | 0.69 | 0.95 | 0.86 | 0.89 |
| overview | 2 | 0.00 | 0.45 | 0.45 | 0.47 |
| behavior | 3 | 0.42 | 0.25 | 0.25 | 0.08 |
| plan | 4 | 0.64 | 0.36 | 0.60 | 0.36 |
| follow_up | 2 | 0.75 | 0.50 | 0.75 | 0.00 |
| rationale | 2 | 1.00 | 0.50 | 1.00 | 0.50 |

## recall@10 by repo

| Repo | Questions | vector only | keyword only | hybrid | hybrid without vectors |
| --- | --- | --- | --- | --- | --- |
| angular_realworld | 9 | 0.76 | 0.67 | 0.84 | 0.56 |
| fastapi_template | 9 | 0.57 | 0.30 | 0.52 | 0.29 |
| writebook | 9 | 0.50 | 0.34 | 0.51 | 0.34 |

## recall@10 by question

| Question | Questions | vector only | keyword only | hybrid | hybrid without vectors |
| --- | --- | --- | --- | --- | --- |
| angular-locate-1 | 1 | 1.00 | 0.50 | 1.00 | 1.00 |
| angular-explain-1 | 1 | 0.33 | 0.00 | 0.33 | 0.33 |
| angular-flow-1 | 1 | 1.00 | 1.00 | 1.00 | 0.67 |
| angular-usage-1 | 1 | 1.00 | 1.00 | 1.00 | 0.80 |
| angular-overview-1 | 1 | 0.00 | 0.50 | 0.50 | 0.75 |
| angular-behavior-1 | 1 | 0.75 | 0.75 | 0.75 | 0.25 |
| angular-plan-1 | 1 | 1.00 | 0.50 | 1.00 | 0.50 |
| angular-plan-2 | 1 | 0.75 | 0.75 | 1.00 | 0.75 |
| angular-follow-up-1 | 1 | 1.00 | 1.00 | 1.00 | 0.00 |
| fastapi-locate-1 | 1 | 1.00 | 0.50 | 1.00 | 0.50 |
| fastapi-locate-2 | 1 | 0.50 | 0.50 | 0.50 | 0.50 |
| fastapi-explain-1 | 1 | 0.83 | 0.17 | 0.67 | 0.33 |
| fastapi-flow-1 | 1 | 0.75 | 0.25 | 0.50 | 0.25 |
| fastapi-usage-1 | 1 | 0.57 | 0.86 | 0.57 | 0.86 |
| fastapi-overview-1 | 1 | 0.00 | 0.40 | 0.40 | 0.20 |
| fastapi-behavior-1 | 1 | 0.50 | 0.00 | 0.00 | 0.00 |
| fastapi-rationale-1 | 1 | 1.00 | 0.00 | 1.00 | 0.00 |
| fastapi-plan-1 | 1 | 0.00 | 0.00 | 0.00 | 0.00 |
| writebook-locate-1 | 1 | 1.00 | 0.50 | 1.00 | 0.50 |
| writebook-explain-1 | 1 | 0.33 | 0.33 | 0.33 | 0.33 |
| writebook-flow-1 | 1 | 0.00 | 0.00 | 0.00 | 0.00 |
| writebook-flow-2 | 1 | 0.33 | 0.00 | 0.33 | 0.00 |
| writebook-usage-1 | 1 | 0.50 | 1.00 | 1.00 | 1.00 |
| writebook-behavior-1 | 1 | 0.00 | 0.00 | 0.00 | 0.00 |
| writebook-rationale-1 | 1 | 1.00 | 1.00 | 1.00 | 1.00 |
| writebook-plan-1 | 1 | 0.80 | 0.20 | 0.40 | 0.20 |
| writebook-follow-up-1 | 1 | 0.50 | 0.00 | 0.50 | 0.00 |

## Missed by hybrid

- angular-explain-1: `src/app/core/auth/services/user.service.ts::UserService.getCurrentUser`, `src/app/core/auth/services/jwt.service.ts::JwtService`
- angular-overview-1: `package.json`, `src/app/app.config.ts`
- angular-behavior-1: `src/app/core/auth/services/user.service.ts::UserService.scheduleRetry`
- fastapi-locate-2: `frontend/src/components/Sidebar/AppSidebar.tsx::AppSidebar`
- fastapi-explain-1: `backend/app/utils.py::generate_password_reset_token`, `backend/app/utils.py::verify_password_reset_token`
- fastapi-flow-1: `frontend/src/hooks/useAuth.ts::useAuth`, `backend/app/crud.py::create_user`
- fastapi-usage-1: `backend/app/api/routes/users.py::delete_user`, `backend/app/api/routes/login.py::recover_password_html_content`, `backend/app/api/routes/utils.py::test_email`
- fastapi-overview-1: `backend/pyproject.toml`, `frontend/package.json`, `backend/app/api/main.py`
- fastapi-behavior-1: `backend/app/api/deps.py::get_current_user`, `frontend/src/main.tsx::handleApiError`
- fastapi-plan-1: `backend/app/models.py::ItemBase`, `backend/app/models.py::ItemUpdate`, `frontend/src/components/Items/AddItem.tsx`, `frontend/src/components/Items/EditItem.tsx`, `frontend/src/components/Items/columns.tsx`
- writebook-explain-1: `app/models/user/transferable.rb::User::Transferable`, `app/controllers/sessions/transfers_controller.rb::Sessions::TransfersController.update`
- writebook-flow-1: `app/javascript/controllers/autosave_controller.js`, `app/helpers/leaves_helper.rb::LeavesHelper.leafable_edit_form`, `app/controllers/leafables_controller.rb::LeafablesController.update`, `app/models/leaf/editable.rb::Leaf::Editable.edit`
- writebook-flow-2: `app/controllers/books/leaves/moves_controller.rb::Books::Leaves::MovesController.create`, `app/models/concerns/positionable.rb::Positionable.move_to_position`
- writebook-behavior-1: `app/models/oauth/refresh_token/rotation.rb::Oauth::RefreshToken::Rotation.rotate!`, `app/models/oauth/refresh_token/rotation.rb::Oauth::RefreshToken::Rotation.successor_for_retry!`, `app/models/oauth/refresh_token.rb::Oauth::RefreshToken.revoke_families`
- writebook-plan-1: `app/models/leaf/editable.rb::Leaf::Editable`, `app/models/edit.rb::Edit`, `config/routes.rb`
- writebook-follow-up-1: `app/models/page.rb::Page.searchable_content`

## Setup

| Repo | Tag | Commit |
| --- | --- | --- |
| https://github.com/realworld-apps/angular-realworld-example-app.git | build-56 | `a7a19c511b0b25aab1d929a4c0fe6ba55aaeff5c` |
| https://github.com/fastapi/full-stack-fastapi-template.git | 0.12.0 | `84c5a9e11a9e58262599e3d772f5386924e02ca7` |
| https://github.com/basecamp/writebook.git | v1.5.1 | `d73a92f0e484ae5635d29c1ea0fe62a7f06c3975` |

- vector only: vector
- keyword only: keyword, text
- hybrid: exact, vector, keyword, text, symbol, path
- hybrid without vectors: exact, keyword, text, symbol, path
- Embedding model: `sentence-transformers/all-MiniLM-L6-v2`
- Index version: 3
- Weights: vector 2.0, keyword 1.0, text 2.0, symbol 0.5, path 0.5
- Rank constant 10, 50 results per signal, minimum score share 0.5, test file factor 0.5

## Changes since the first run

This section is written by hand. The questions have not changed since they were frozen in `fb13169`, before the first run.

| Hybrid | recall@10 | MRR | file recall@10 |
| --- | --- | --- | --- |
| First run: vector 1.0, text 1.0 | 0.604 | 0.555 | 0.692 |
| Now: vector 2.0, text 2.0 | 0.622 | 0.589 | 0.699 |

In the first run, hybrid was behind vector-only (0.609). Keyword, symbol, and path lists often repeat one word match, so together they outvoted the vector list. Vector now weighs as much as those three. Raising it alone hid docs and manifests, which have no vectors, so text went up with it.

- Better by kind: locate, flow, and plan. Worse by kind: explain, usage, and overview.
- The lead over vector-only is 0.013, which is less than one question. Read it as "at least as good", not as a clear win.
- About two dozen weight settings were compared on these same questions, so the score is slightly optimistic. Others reached up to 0.653. This one was chosen because its rule is simple and it keeps docs findable, which most of the higher-scoring ones did not.
- Dropping more filler words, such as "happens" and "someone", made no real difference and was left out.
- Search alone finds nothing expected for `fastapi-behavior-1`, `fastapi-plan-1`, `writebook-flow-1`, and `writebook-behavior-1`. Their wording shares little with the code.
