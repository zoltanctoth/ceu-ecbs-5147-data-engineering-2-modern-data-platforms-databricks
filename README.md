# Data Engineering 2: Modern Data Platforms, Databricks

Class repository for ECBS5147 at the Central European University.

## Start here

1. **Create your Databricks account.** [Sign up for Databricks Free Edition](https://login.databricks.com/signup?provider=DB_FREE_TIER). It is free. The [official guide](https://docs.databricks.com/aws/en/getting-started/free-edition) explains what you get.
2. **Open the slides.** [Course slides on Google Slides](https://docs.google.com/presentation/d/1hJ3YPsayNa-qugUvaJuXAobCO04o2bNGaf-AG94Z8Zs/edit?usp=sharing)
3. **Get the notebooks.** They are in [ceu-modern-data-platforms-databricks](https://github.com/zoltanctoth/ceu-modern-data-platforms-databricks). That repository is archived, so you can read and clone it but not open issues or pull requests.
4. **Hand in your Databricks key** with the link you get in class.

## Create a Databricks access token

1. Open your Databricks workspace.
2. Click your username at the top right, then **Settings**, then **Developer**.
3. Next to **Access tokens**, click **Manage**, then **Generate new token**.
4. Set the lifetime to 90 days.
5. Choose **Other APIs** and add three scopes: `workspace`, `jobs` and `scim`.
6. Generate it and copy it right away. Databricks shows it only once.

You also need your workspace address. Copy it from your browser while Databricks is open. It looks like `https://dbc-1234abcd-5678.cloud.databricks.com`.

A token works like a password for your workspace. Never commit it to git or post it in a chat. When the course is over, revoke it on the same **Access tokens** page.

## The key hand-in app

[`keys-app/`](keys-app/) is the small web app that collects the tokens. Its [README](keys-app/README.md) explains how it works.
