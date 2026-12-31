ROLES = [
    {
        'value': 'admin',
        'label': 'Admin',
        'description': 'Can manage project members and settings.',
    },
    {
        'value': 'developer',
        'label': 'Developer',
        'description': 'Can access dev assistant and project knowledge.',
    },
    {
        'value': 'qa',
        'label': 'QA',
        'description': 'Can access dashboard and project knowledge.',
    },
    {
        'value': 'product',
        'label': 'Product',
        'description': 'Can access dashboard, dev assistant and project knowledge.',
    },
    {
        'value': 'support_assistant',
        'label': 'Support Assistant',
        'description': 'Can access the support assistant only.',
    },
]

ROLE_VALUES = [r['value'] for r in ROLES]

TABS = [
    {
        'key': 'dashboard',
        'label': 'Dashboard',
        'allowed_roles': ['admin', 'developer', 'qa', 'product'],
    },
    {
        'key': 'dev_assistant',
        'label': 'Dev Assistant',
        'allowed_roles': ['developer', 'product'],
    },
    {
        'key': 'project_knowledge',
        'label': 'Project Knowledge',
        'allowed_roles': ['developer', 'qa', 'product'],
    },
    {
        'key': 'admin_settings',
        'label': 'Admin Settings',
        'allowed_roles': ['admin'],
    },
    {
        'key': 'support_assistant',
        'label': 'Support Assistant',
        'allowed_roles': ['support_assistant'],
    },
]
