CREATE DATABASE IF NOT EXISTS alertflow_cognitive CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
GRANT ALL ON alertflow_cognitive.* TO 'alertflow'@'%';
CREATE USER IF NOT EXISTS 'agent_app'@'%' IDENTIFIED BY 'agent';
GRANT ALL ON alertflow_cognitive.* TO 'agent_app'@'%';

CREATE DATABASE IF NOT EXISTS alertflow_knowledge CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
CREATE USER IF NOT EXISTS 'knowledge_app'@'%' IDENTIFIED BY 'knowledge';
GRANT ALL ON alertflow_knowledge.* TO 'knowledge_app'@'%';
