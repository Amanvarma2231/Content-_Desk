@echo off
setlocal
set REMOTE_URL=https://github.com/Amanvarma2231/Content-_Desk.git

echo Initializing Git repository if needed...
if not exist .git (
  git init
)

echo Adding files to Git...
git add .

echo Creating a commit...
git commit -m "Initial commit" >nul 2>&1
if errorlevel 1 (
  echo No changes to commit or Git user identity is not configured.
  echo Please configure Git with: git config --global user.name "Your Name" and git config --global user.email "you@example.com"
  exit /b 1
)

echo Switching to main branch...
git branch -M main

echo Setting remote origin...
git remote remove origin >nul 2>&1
git remote add origin %REMOTE_URL%

echo Pushing to GitHub...
git push -u origin main
