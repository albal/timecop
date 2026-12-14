# Installing timecop on a Synology NAS (Container Manager)

## 1. Prepare each NAS being checked
On every NAS listed in `config.yaml`:
- Control Panel > User & Group: create user `timecop` with the password you put in `config.yaml`.
- Give it **Read only** access to the Time Machine shared folder (deny everything else).
- Control Panel > File Services > SMB > Advanced: minimum SMB protocol must be SMB2 or higher (default).

## 2. Copy the files to the NAS that will run the container
1. In File Station, open the `docker` shared folder (Container Manager creates it) and
   create a folder named `timecop`.
2. Upload the contents of this bundle into `docker/timecop`, so you have:
   ```
   docker/timecop/docker-compose.yml
   docker/timecop/Dockerfile
   docker/timecop/requirements.txt
   docker/timecop/timecop.py
   docker/timecop/config.yaml
   docker/timecop/data/
   ```
3. Edit `config.yaml` (Text Editor package, or edit before uploading): set the real
   passwords, the Slack `webhook_url`, and check the share names.

## 3. Create the project
1. Container Manager > **Project** > **Create**.
2. Project name: `timecop`. Path: `/docker/timecop`.
3. Source: **Use existing docker-compose.yml**.
4. Skip the Web Station page, then **Done**. Container Manager builds the image (needs
   internet access to download the Python base image, takes a minute or two) and starts it.

## 4. Check it works
Container Manager > Container > `timecop` > **Log**. Within a minute you should see one
line per Mac, like:
```
INFO ds.office / TimeMachine / MacBook-Pro: last backup 2026-12-14 09:12 GMT (snapshot history)
```
`STATUS_LOGON_FAILURE` means the username or password is wrong; `cannot read share`
means the share name is wrong or the user has no access to it.

## Changing things later
- **config.yaml**: just edit it. The change is picked up at the next hourly check.
- **timecop.py** (new version): replace the file, then Project > `timecop` > **Action > Build**.
- To force an immediate check: Container > `timecop` > **Action > Restart**.
