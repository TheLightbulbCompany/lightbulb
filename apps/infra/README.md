# Welcome to your CDK TypeScript project

This is a blank project for CDK development with TypeScript.

The `cdk.json` file tells the CDK Toolkit how to execute your app.

## Useful commands

* `npm run build`   compile typescript to js
* `npm run watch`   watch for changes and compile
* `npm run test`    perform the jest unit tests
* `npx cdk deploy`  deploy this stack to your default AWS account/region
* `npx cdk diff`    compare deployed stack with current state
* `npx cdk synth`   emits the synthesized CloudFormation template

## Clearing old backend images (monthly, by hand)

Every deploy pushes the backend image to the CDK bootstrap ECR repo, tagged with its hash, and nothing
expires it. Clear it with `cdk gc` (AWS's tool for this; still behind `--unstable=gc`):

```sh
gh run list -R TheLightbulbCompany/lightbulb --workflow deploy.yml --status in_progress  # must be empty
eval "$(aws configure export-credentials --profile isol8-admin --format env)"  # cdk cannot read the SSO profile itself
AWS_REGION=us-east-1 npx cdk gc aws://877352799272/us-east-1 --unstable=gc --type=ecr \
  --action=print --created-buffer-days=7   # count first; then --action=full --confirm=false
```

- `cdk gc` keeps an image when any live CloudFormation template names its tag, so the image dev and prod
  run now is always kept, even when prod is weeks behind dev.
- `--created-buffer-days=7` also keeps everything pushed in the last week: the previous prod image after a
  recent prod deploy, and whatever a deploy is pushing right now (CDK says not to run gc during a deploy).
- An older commit can still be deployed: `cdk deploy` pushes its image again when the tag is missing.
- Never use an ECR "keep the last N" or "older than N days" lifecycle rule here: it can delete the
  image prod runs on, and prod's next task start would fail.
- Not in `deploy.yml`: `cdk gc` runs with the caller's own credentials, and the GitHub role can only assume
  the `cdk-*` bootstrap roles.
