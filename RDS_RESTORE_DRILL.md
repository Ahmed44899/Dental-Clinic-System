# RDS snapshot restore drill

Status: prepared from read-only AWS inspection on 2026-10-01. Not executed.

This drill proves that an RDS snapshot can become a separate, reachable
PostgreSQL instance. It does not modify, replace, stop, or delete the production
database. Run one section at a time and inspect its output before continuing.

## What the drill creates

- One temporary private, Single-AZ `db.t4g.micro` RDS instance.
- Twenty GB of restored `gp3` storage.
- One read-only one-off ECS validation task.
- No DNS, load-balancer, ECS service, production secret, or production database
  changes.

`db.t4g.micro` is Free Plan eligible, but a second concurrent database can still
consume account credits or billable usage. Delete the drill instance immediately
after validation. AWS budget alerts help monitor costs; they are not a hard
spending cap.

## Verified source configuration

- Source DB: `dental-clinic-db`
- PostgreSQL 16.14, `db.t4g.micro`, 20 GB `gp3`
- Private and Single-AZ
- DB subnet group: `dental-clinic-db-subnets`
- DB security group: `sg-000683def478dbca9`
- ECS security group: `sg-040315b5c07f3d4d0`
- ECS task definition at inspection: `dental-clinic-web:5`
- Production backup retention: one day

Re-inspect these values on drill day because AWS state can change.

## 1. Variables and read-only preflight

Run PowerShell from the authoritative repository:

```powershell
Set-Location "C:\Users\Shata\Desktop\Dental clinic claude\dental_clinic"
$AWS_PROFILE = "dental-clinic-learning"
$AWS_REGION = "us-east-1"
$SOURCE_DB = "dental-clinic-db"
$CLUSTER = "dental-clinic"
$SERVICE = "dental-clinic-web"
$NETWORK_FILE = "file://aws/ecs-run-task-network.json"

aws sts get-caller-identity --profile $AWS_PROFILE --region $AWS_REGION --query "{Account:Account,Arn:Arn}" --output json
aws rds describe-db-instances --db-instance-identifier $SOURCE_DB --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstances[0].{Id:DBInstanceIdentifier,Status:DBInstanceStatus,Endpoint:Endpoint.Address,Engine:Engine,Version:EngineVersion,Class:DBInstanceClass,Storage:StorageType,AllocatedGB:AllocatedStorage,Encrypted:StorageEncrypted,Public:PubliclyAccessible,MultiAZ:MultiAZ,SubnetGroup:DBSubnetGroup.DBSubnetGroupName,SecurityGroups:VpcSecurityGroups[].VpcSecurityGroupId}" --output json
curl.exe -sS https://app.dentomanager.com/health/
```

Require account `449952322520`, source status `available`, encryption `true`,
public access `false`, and `{"status":"ok"}`.

Select the newest available automated snapshot and create a unique drill name:

```powershell
$SNAPSHOT_ID = aws rds describe-db-snapshots --db-instance-identifier $SOURCE_DB --snapshot-type automated --profile $AWS_PROFILE --region $AWS_REGION --query "reverse(sort_by(DBSnapshots[?Status=='available'],&SnapshotCreateTime))[0].DBSnapshotIdentifier" --output text
if (-not $SNAPSHOT_ID -or $SNAPSHOT_ID -eq "None") { throw "No available automated snapshot" }
$DRILL_SUFFIX = (Get-Date).ToUniversalTime().ToString("yyyyMMdd-HHmmss")
$DRILL_DB_ID = "dental-clinic-restore-drill-$DRILL_SUFFIX"
$DELETE_AFTER = (Get-Date).ToUniversalTime().AddHours(3).ToString("yyyy-MM-ddTHH:mm:ssZ")
Write-Host "Snapshot: $SNAPSHOT_ID"
Write-Host "Temporary DB: $DRILL_DB_ID"
Write-Host "Delete by: $DELETE_AFTER"
```

Stop if the snapshot or temporary identifier is unexpected.

## 2. Cost gate and restore

This command begins the cost-bearing part of the drill. Run it only when there
is enough time to wait for the restore, validate it, and delete it in one session.

```powershell
if ($DRILL_DB_ID -notlike "dental-clinic-restore-drill-*") { throw "Unsafe drill identifier" }
if ($DRILL_DB_ID -eq $SOURCE_DB) { throw "Refusing to target production" }
aws rds restore-db-instance-from-db-snapshot --db-instance-identifier $DRILL_DB_ID --db-snapshot-identifier $SNAPSHOT_ID --db-instance-class db.t4g.micro --storage-type gp3 --db-subnet-group-name dental-clinic-db-subnets --vpc-security-group-ids sg-000683def478dbca9 --no-publicly-accessible --no-multi-az --no-deletion-protection --backup-retention-period 0 --no-copy-tags-to-snapshot --no-enable-iam-database-authentication --tags "Key=Project,Value=DentalClinic" "Key=Environment,Value=restore-drill" "Key=DeleteAfter,Value=$DELETE_AFTER" --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstance.{Id:DBInstanceIdentifier,Status:DBInstanceStatus,Class:DBInstanceClass,Public:PubliclyAccessible,DeletionProtection:DeletionProtection}" --output json
if ($LASTEXITCODE -ne 0) { throw "Restore request failed" }
aws rds wait db-instance-available --db-instance-identifier $DRILL_DB_ID --profile $AWS_PROFILE --region $AWS_REGION
if ($LASTEXITCODE -ne 0) { throw "Restore did not become available" }
```

A restore can take several minutes. RDS creates a new endpoint; it never restores
over the existing instance.

## 3. Prove isolation before connecting

```powershell
$SOURCE_ENDPOINT = aws rds describe-db-instances --db-instance-identifier $SOURCE_DB --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstances[0].Endpoint.Address" --output text
$DRILL = aws rds describe-db-instances --db-instance-identifier $DRILL_DB_ID --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstances[0].{Id:DBInstanceIdentifier,Status:DBInstanceStatus,Endpoint:Endpoint.Address,Encrypted:StorageEncrypted,Public:PubliclyAccessible,MultiAZ:MultiAZ,Class:DBInstanceClass,AllocatedGB:AllocatedStorage,SubnetGroup:DBSubnetGroup.DBSubnetGroupName,SecurityGroups:VpcSecurityGroups[].VpcSecurityGroupId}" --output json | ConvertFrom-Json
$DRILL | ConvertTo-Json -Depth 5
$DRILL_ENDPOINT = $DRILL.Endpoint
if ($DRILL.Id -ne $DRILL_DB_ID) { throw "Wrong restored instance" }
if ($DRILL.Status -ne "available") { throw "Restored instance is not available" }
if ($DRILL_ENDPOINT -eq $SOURCE_ENDPOINT) { throw "Restore is not isolated" }
if ($DRILL.Public -ne $false -or $DRILL.Encrypted -ne $true) { throw "Unsafe restored configuration" }
```

Do not continue unless the source and drill endpoints are different.

## 4. Validate the restored database from ECS

The task below overrides only `DB_HOST`. It retains the current production image,
database name, SSL requirement, IAM role, and RDS secret. The Python statements
perform read-only SQL and print no patient data or credentials.

```powershell
$TASK_DEFINITION_ARN = aws ecs describe-services --cluster $CLUSTER --services $SERVICE --profile $AWS_PROFILE --region $AWS_REGION --query "services[0].taskDefinition" --output text
$validationCode = 'import os; from django.db import connection; assert connection.settings_dict["HOST"] == os.environ["DB_HOST"] and os.environ["DB_HOST"].startswith("dental-clinic-restore-drill-"), "Unexpected database host"; c=connection.cursor(); c.execute("SET default_transaction_read_only = on"); c.execute("SELECT current_database(), current_user, COUNT(*) FROM django_migrations"); row=c.fetchone(); assert row[0] == "dental_clinic" and row[2] > 0, "Missing database or migrations"; print(row); c.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=current_schema()"); count=c.fetchone()[0]; assert count > 0, "No restored tables"; print(("public_tables", count))'
$overrides = [ordered]@{
    containerOverrides = @(
        [ordered]@{
            name = "web"
            environment = @([ordered]@{name = "DB_HOST"; value = $DRILL_ENDPOINT})
            command = @("python", "manage.py", "shell", "-c", $validationCode)
        }
    )
}
$OVERRIDES_PATH = Join-Path ([System.IO.Path]::GetTempPath()) "dental-clinic-restore-validation-$DRILL_SUFFIX.json"
[System.IO.File]::WriteAllText($OVERRIDES_PATH, ($overrides | ConvertTo-Json -Depth 20), [System.Text.UTF8Encoding]::new($false))
$run = aws ecs run-task --cluster $CLUSTER --launch-type FARGATE --task-definition $TASK_DEFINITION_ARN --network-configuration $NETWORK_FILE --overrides "file://$OVERRIDES_PATH" --profile $AWS_PROFILE --region $AWS_REGION --output json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or @($run.failures).Count -gt 0 -or @($run.tasks).Count -ne 1) { $run | ConvertTo-Json -Depth 20; throw "Validation task did not start" }
$VALIDATION_TASK_ARN = $run.tasks[0].taskArn
aws ecs wait tasks-stopped --cluster $CLUSTER --tasks $VALIDATION_TASK_ARN --profile $AWS_PROFILE --region $AWS_REGION
if ($LASTEXITCODE -ne 0) { throw "Validation task wait failed" }
$task = aws ecs describe-tasks --cluster $CLUSTER --tasks $VALIDATION_TASK_ARN --profile $AWS_PROFILE --region $AWS_REGION --output json | ConvertFrom-Json
$container = $task.tasks[0].containers | Where-Object name -eq "web"
$taskId = $VALIDATION_TASK_ARN.Split("/")[-1]
aws logs get-log-events --log-group-name /ecs/dental-clinic-web --log-stream-name "web/web/$taskId" --start-from-head --profile $AWS_PROFILE --region $AWS_REGION --query "events[].message" --output text
if (@($container).Count -ne 1 -or $null -eq $container.exitCode -or $container.exitCode -ne 0) { throw "Restore validation failed: exit $($container.exitCode), $($container.reason)" }
Write-Host "Restore validation passed: $VALIDATION_TASK_ARN"
```

Success means the output includes database `dental_clinic`, a nonzero migration
count, a nonzero public-table count, and container exit code zero.

If authentication fails, do not change production credentials. Keep the source
untouched, inspect whether its managed password rotated after the chosen snapshot,
and then decide whether to repeat with a newer recovery point.

## 5. Delete only the temporary instance

This deletion is intentionally guarded by both the identifier prefix and an
explicit comparison with the production identifier.

```powershell
if ($DRILL_DB_ID -notlike "dental-clinic-restore-drill-*") { throw "Unsafe deletion identifier" }
if ($DRILL_DB_ID -eq $SOURCE_DB) { throw "Refusing to delete production" }
aws rds describe-db-instances --db-instance-identifier $DRILL_DB_ID --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstances[0].{Id:DBInstanceIdentifier,Endpoint:Endpoint.Address,Status:DBInstanceStatus,DeletionProtection:DeletionProtection}" --output json
aws rds delete-db-instance --db-instance-identifier $DRILL_DB_ID --skip-final-snapshot --delete-automated-backups --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstance.{Id:DBInstanceIdentifier,Status:DBInstanceStatus}" --output json
if ($LASTEXITCODE -ne 0) { throw "Temporary database deletion failed" }
aws rds wait db-instance-deleted --db-instance-identifier $DRILL_DB_ID --profile $AWS_PROFILE --region $AWS_REGION
if ($LASTEXITCODE -ne 0) { throw "Temporary database still exists" }
$remaining = aws rds describe-db-instances --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstances[?DBInstanceIdentifier=='$DRILL_DB_ID'].DBInstanceIdentifier" --output text
if ($remaining) { throw "Temporary database still appears in inventory" }
Remove-Item -LiteralPath $OVERRIDES_PATH -ErrorAction SilentlyContinue
curl.exe -sS https://app.dentomanager.com/health/
aws rds describe-db-instances --db-instance-identifier $SOURCE_DB --profile $AWS_PROFILE --region $AWS_REGION --query "DBInstances[0].{Id:DBInstanceIdentifier,Status:DBInstanceStatus,Endpoint:Endpoint.Address,DeletionProtection:DeletionProtection}" --output json
```

Require the production health response, source status `available`, and deletion
protection `true`. Record the snapshot ID, temporary instance ID, task ARN,
validation output, deletion confirmation, start time, end time, and operator.

## Failure rules

- Never point the ECS service at the drill endpoint.
- Never run migrations against the drill as part of this restore test.
- Never change or delete `dental-clinic-db` during the drill.
- If restore or validation fails, production remains independent and online.
- If cleanup is interrupted, resume section 5 using the recorded drill identifier.
- Do not use `--skip-final-snapshot` for production. It is used here only because
  the temporary instance was itself created from a backup and contains no new data.

## References

- AWS RDS snapshot restore: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_RestoreFromSnapshot.html
- AWS CLI restore command: https://docs.aws.amazon.com/cli/latest/reference/rds/restore-db-instance-from-db-snapshot.html
- AWS RDS Free Tier: https://aws.amazon.com/rds/free/
